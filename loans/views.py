from decimal import Decimal
import logging
import re

from django.http import HttpResponse
from rest_framework import viewsets, status, permissions
from rest_framework.decorators import action
from rest_framework.response import Response

from django.utils import timezone
from django.utils.dateparse import parse_date
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum, Count, Value, CharField, Exists, OuterRef, Subquery
from django.db.models.functions import Coalesce, TruncDate, Concat

from accounts.models import Customer, Lender
from banking.models import BankAccount

from .models import (
    CollectionPayment,
    FundingMethodRecommendation,
    Loan,
    Payment,
    LoanStateEvent,
    FundedPayment,
    LoanFormula,
    BankHoliday,
)
from .services import LoanService
from .zumrails import (
    CollectionService,
    FundingConfigurationService,
    FundingService,
    SettlementService,
    ZumRailsRequestError,
    funding_configuration_ready,
)
from .serializers import (
    CollectionExportRowSerializer,
    CollectionInitiateSerializer,
    CollectionPaymentSerializer,
    CollectionSettingsSerializer,
    CollectionsAccountChangeAuditSerializer,
    CollectionsAccountUpdateSerializer,
    FundingMethodRecommendationSerializer,
    LendingSettingsSerializer,
    LoanFormulaSerializer,
    LoanSerializer,
    LoanListSerializer,
    LoanCreateSerializer,
    PaymentSerializer,
    PaymentCreateSerializer,
    LoanApproveSerializer,
    LoanAmountUpdateSerializer,
    LoanScheduleAdjustSerializer,
    PaymentScheduleItemUpdateSerializer,
    PaymentDeferSerializer,
    PaymentMarkPaidSerializer,
    LoanDeclineSerializer,
    LoanFundSerializer,
    LoanFundingConfigurationSerializer,
    RecordPaymentSerializer,
    ApplyRebateSerializer,
    RecordedPaymentUpdateSerializer,
    LoanStateEventSerializer,
    LoanReactivateSerializer,
    FundedPaymentSerializer,
    BankHolidaySerializer,
    BankHolidayUploadRowSerializer,
    TrusteeStatementSerializer,
)
from .statements import build_trustee_statement_pdf

logger = logging.getLogger(__name__)


class StaffOnlyPermission(permissions.BasePermission):
    def has_permission(self, request, view):
        return bool(
            request.user
            and request.user.is_authenticated
            and request.user.user_type == 'staff'
        )


class ManagerOrAdminPermission(permissions.BasePermission):
    """Staff Manager (4) or Admin (5) only."""

    def has_permission(self, request, view):
        user = request.user
        return bool(
            user
            and user.is_authenticated
            and getattr(user, 'user_type', None) == 'staff'
            and getattr(user, 'has_permission', lambda _lvl: False)(4)
        )


# =====================================================
# LOANS
# =====================================================


class LoanFormulaViewSet(viewsets.ModelViewSet):
    queryset = LoanFormula.objects.all()
    serializer_class = LoanFormulaSerializer
    permission_classes = [StaffOnlyPermission]

    def get_queryset(self):
        qs = super().get_queryset().filter(lender=self.request.user.effective_lender)

        is_active = self.request.query_params.get('is_active')
        if is_active is not None:
            qs = qs.filter(is_active=is_active.lower() == 'true')

        loan_type = self.request.query_params.get('loan_type')
        if loan_type:
            qs = qs.filter(loan_type=loan_type)

        return qs

    def perform_create(self, serializer):
        serializer.save(lender=self.request.user.effective_lender)


class FundingMethodRecommendationViewSet(viewsets.ModelViewSet):
    queryset = FundingMethodRecommendation.objects.all()
    serializer_class = FundingMethodRecommendationSerializer
    permission_classes = [StaffOnlyPermission]

    def get_queryset(self):
        qs = super().get_queryset()
        is_active = self.request.query_params.get('is_active')
        if is_active is not None:
            qs = qs.filter(is_active=is_active.lower() == 'true')
        return qs

class LoanViewSet(viewsets.ModelViewSet):
    queryset = Loan.objects.select_related(
        'customer', 'bank_account', 'approved_by', 'active_status_payment'
    ).prefetch_related('payments', 'state_events')

    permission_classes = [StaffOnlyPermission]

    # -------------------------
    # SERIALIZER SWITCH
    # -------------------------
    def get_serializer_class(self):
        if self.action == 'list':
            return LoanListSerializer
        if self.action == 'create':
            return LoanCreateSerializer
        return LoanSerializer

    # -------------------------
    # QUERY FILTERING
    # -------------------------
    TERMINAL_FUNDING_FAILURE_STATUSES = ('failed', 'returned', 'cancelled')

    @staticmethod
    def _exclude_active_funding(qs):
        """Hide loans that already have funding processing/completed at Zūm."""
        active_funding = FundedPayment.objects.filter(
            loan_id=OuterRef('pk'),
            status__in=['processing', 'completed'],
        )
        return qs.exclude(Exists(active_funding))

    @classmethod
    def _failed_funding_exists(cls):
        return FundedPayment.objects.filter(
            loan_id=OuterRef('pk'),
            status__in=cls.TERMINAL_FUNDING_FAILURE_STATUSES,
        )

    @staticmethod
    def _param_values(raw):
        """Comma-separated filter values (a single value still works)."""
        return [part.strip() for part in (raw or '').split(',') if part.strip()]

    @classmethod
    def _status_bucket_q(cls, value):
        """One status filter value; the funding buckets match status_summary's counts."""
        if value in ('eft_active', 'interac_active'):
            return Loan.active_status_filter(value.removesuffix('_active'))
        if value not in ('funding_failed', 'approved_pending_signature', 'approved_pending_funding'):
            return Q(status=value)
        from contracts.models import Contract

        active_funding = FundedPayment.objects.filter(
            loan_id=OuterRef('pk'),
            status__in=['processing', 'completed'],
        )
        awaiting_funding = Q(status='pending_funding') & ~Exists(active_funding)
        if value == 'funding_failed':
            return awaiting_funding & Exists(cls._failed_funding_exists())
        signed = Q(contract_signed_at__isnull=False) | Exists(
            Contract.objects.filter(loan_id=OuterRef('pk'), status='signed')
        )
        if value == 'approved_pending_signature':
            return awaiting_funding & ~signed
        return awaiting_funding & signed

    @classmethod
    def _annotate_funding_failure(cls, qs):
        latest_failed = FundedPayment.objects.filter(
            loan_id=OuterRef('pk'),
            status__in=cls.TERMINAL_FUNDING_FAILURE_STATUSES,
        ).order_by('-created_at')
        return qs.annotate(
            funding_failure_reason=Subquery(latest_failed.values('failure_reason')[:1]),
            funding_failure_status=Subquery(latest_failed.values('status')[:1]),
        )

    RETURNED_COLLECTION_STATUSES = ('failed', 'returned', 'rejected')

    @classmethod
    def _returned_collection_q(cls):
        return (
            Q(status__in=cls.RETURNED_COLLECTION_STATUSES)
            | Q(zum_status__icontains='Failed')
            | Q(zum_status__iexact='Returned')
            | Q(zum_status__iexact='Rejected')
        ) & ~Q(status='cancelled')

    @classmethod
    def _returned_collections_queryset(cls, request):
        qs = CollectionPayment.objects.filter(
            cls._returned_collection_q(),
            loan__customer__lender=request.user.effective_lender,
        ).select_related('loan', 'loan__customer', 'payment').annotate(
            effective_returned_at=Coalesce('returned_at', 'updated_at', 'initiated_at'),
        )
        date_from = request.query_params.get('date_from')
        if date_from:
            parsed_from = parse_date(date_from)
            if parsed_from:
                qs = qs.filter(effective_returned_at__date__gte=parsed_from)
        date_to = request.query_params.get('date_to')
        if date_to:
            parsed_to = parse_date(date_to)
            if parsed_to:
                qs = qs.filter(effective_returned_at__date__lte=parsed_to)
        search = request.query_params.get('search')
        if search:
            raw = search.strip()
            if raw:
                qs = qs.filter(
                    Q(loan__id__icontains=raw) |
                    Q(loan__customer__first_name__icontains=raw) |
                    Q(loan__customer__last_name__icontains=raw) |
                    Q(loan__customer__email__icontains=raw) |
                    Q(loan__customer__portal_user__email__icontains=raw) |
                    Q(loan__customer__portal_user__flinks_email__icontains=raw) |
                    Q(loan__customer__phone__icontains=raw) |
                    Q(loan__customer__phone_normalized__icontains=raw) |
                    Q(loan__customer__arrive_application_id__icontains=raw) |
                    Q(loan__customer__arrive_event_id__icontains=raw) |
                    Q(loan__customer__arrive_zum_user_id__icontains=raw)
                )
        return qs.order_by('-effective_returned_at', '-created_at')

    @staticmethod
    def _customer_source_fields(customer):
        source = (getattr(customer, 'source', None) or '').strip()
        return {
            'customer_source': source,
            'is_arrive': (
                source == 'arrive'
                or bool(getattr(customer, 'arrive_application_id', None))
            ),
        }

    @staticmethod
    def _collection_export_row(collection):
        customer = collection.loan.customer
        name = (
            f'{(customer.first_name or "").strip()} {(customer.last_name or "").strip()}'
        ).strip()
        return {
            'id': collection.id,
            'loan_id': collection.loan_id,
            'customer_id': customer.id,
            'customer_name': name or (customer.email or ''),
            'customer_email': customer.email or '',
            'customer_phone': customer.phone or '',
            **LoanViewSet._customer_source_fields(customer),
            'reason': collection.failure_reason or '',
            'missed_amount': collection.amount,
            'balance': collection.loan.balance,
            'returned_at': collection.returned_at or collection.updated_at or collection.initiated_at,
            'status': collection.status,
            'is_problematic': False,
            'risk_label': '',
        }

    @staticmethod
    def _with_collection_risk(rows):
        from .collection_policy import annotate_problematic_loans

        loan_ids = [row['loan_id'] for row in rows if row.get('loan_id')]
        risk = annotate_problematic_loans(loan_ids)
        for row in rows:
            payload = risk.get(str(row['loan_id']), {})
            row['is_problematic'] = bool(payload.get('is_problematic'))
            row['risk_label'] = payload.get('risk_label') or ''
        return rows

    def _filtered_queryset(self, *, ignore_status=False, ignore_dates=False):
        qs = super().get_queryset().filter(customer__lender=self.request.user.effective_lender)

        status_param = None if ignore_status else self.request.query_params.get('status')
        if status_param:
            statuses = self._param_values(status_param)
            if statuses:
                status_query = Q()
                for value in statuses:
                    status_query |= self._status_bucket_q(value)
                qs = qs.filter(status_query)
            # Pending Funding tab = still needs funding (not already sent / in progress).
            if statuses == ['pending_funding']:
                qs = self._exclude_active_funding(qs)

        needs_retry = (self.request.query_params.get('needs_funding_retry') or '').strip().lower()
        if needs_retry in ('true', '1', 'yes'):
            qs = qs.filter(status='pending_funding').filter(Exists(self._failed_funding_exists()))
            qs = self._exclude_active_funding(qs)

        contract_signed_param = (self.request.query_params.get('contract_signed') or '').strip().lower()
        if contract_signed_param in ('true', '1', 'yes'):
            qs = qs.filter(
                Q(contract_signed_at__isnull=False) | Q(contracts__status='signed')
            ).distinct()
        elif contract_signed_param in ('false', '0', 'no'):
            qs = qs.filter(contract_signed_at__isnull=True).exclude(
                contracts__status='signed'
            )

        ai_decisions = self._param_values(self.request.query_params.get('ai_decision'))
        if ai_decisions:
            qs = qs.filter(ai_decision__in=ai_decisions)
        decline_reasons = self._param_values(self.request.query_params.get('decline_reason'))
        if decline_reasons:
            reason_query = Q()
            for reason in decline_reasons:
                reason_query |= Q(decline_reason=reason) | Q(decline_reason__startswith=f'{reason}\n')
            qs = qs.filter(status='human_declined').filter(reason_query)

        ibv_status_param = self.request.query_params.get('ibv_status')
        if ibv_status_param == 'pending':
            qs = qs.filter(Q(status='ibv_pending') | Q(customer__banking_verified=False))
        elif ibv_status_param == 'completed':
            qs = qs.filter(customer__banking_verified=True)

        customer_id = self.request.query_params.get('customer_id')
        if customer_id:
            qs = qs.filter(customer_id=customer_id)

        loan_type = self.request.query_params.get('type')
        if loan_type:
            qs = qs.filter(type=loan_type)

        provinces = self._param_values(self.request.query_params.get('province'))
        if provinces:
            qs = qs.filter(customer__province__in=provinces)

        source = self.request.query_params.get('source')
        if source:
            normalized_source = source.strip().lower()
            if normalized_source == 'arrive':
                qs = qs.filter(
                    Q(customer__source='arrive') |
                    (
                        Q(customer__arrive_application_id__isnull=False) &
                        ~Q(customer__arrive_application_id='')
                    )
                )
            elif normalized_source in ('organic', 'landing', 'kyc'):
                qs = qs.exclude(customer__source__in=('arrive', 'alphaloans', 'list')).filter(
                    Q(customer__arrive_application_id__isnull=True) |
                    Q(customer__arrive_application_id='')
                )
            elif normalized_source in ('alphaloans', 'list'):
                qs = qs.filter(customer__source=normalized_source)

        is_active_param = self.request.query_params.get('is_active')
        if is_active_param is not None:
            normalized = is_active_param.strip().lower()
            if normalized in ['true', '1', 'yes']:
                qs = qs.filter(is_active=True)
            elif normalized in ['false', '0', 'no']:
                qs = qs.filter(is_active=False)

        search = self.request.query_params.get('search')
        if search:
            raw = search.strip()
            if raw:
                qs = qs.annotate(
                    _customer_full_name=Concat(
                        'customer__first_name',
                        Value(' '),
                        'customer__last_name',
                        output_field=CharField(),
                    )
                )
                filters = (
                    Q(id__icontains=raw) |
                    Q(customer__first_name__icontains=raw) |
                    Q(customer__last_name__icontains=raw) |
                    Q(customer__email__icontains=raw) |
                    Q(customer__portal_user__email__icontains=raw) |
                    Q(customer__portal_user__flinks_email__icontains=raw) |
                    Q(customer__phone__icontains=raw) |
                    Q(customer__phone_normalized__icontains=raw) |
                    Q(customer__id__icontains=raw) |
                    Q(customer__portal_user__flinks_name__icontains=raw) |
                    Q(customer__arrive_application_id__icontains=raw) |
                    Q(customer__arrive_event_id__icontains=raw) |
                    Q(customer__arrive_zum_user_id__icontains=raw) |
                    Q(_customer_full_name__icontains=raw)
                )

                # Multi-word English names: each token can match first or last name.
                tokens = [token for token in raw.split() if token]
                if len(tokens) >= 2:
                    name_q = Q()
                    for token in tokens:
                        name_q &= (
                            Q(customer__first_name__icontains=token) |
                            Q(customer__last_name__icontains=token) |
                            Q(_customer_full_name__icontains=token)
                        )
                    filters |= name_q

                # Phone search ignores formatting: "(416) 555-0100" → "4165550100".
                digits = re.sub(r'\D', '', raw)
                if len(digits) >= 3:
                    filters |= (
                        Q(customer__phone__icontains=digits) |
                        Q(customer__phone_normalized__icontains=digits)
                    )

                qs = qs.filter(filters)

        if not ignore_dates:
            date_from = self.request.query_params.get('date_from')
            if date_from:
                parsed_from = parse_date(date_from)
                if parsed_from:
                    qs = qs.filter(
                        Q(funded_at__date__gte=parsed_from) |
                        Q(funded_at__isnull=True, created_at__date__gte=parsed_from)
                    )

            date_to = self.request.query_params.get('date_to')
            if date_to:
                parsed_to = parse_date(date_to)
                if parsed_to:
                    qs = qs.filter(
                        Q(funded_at__date__lte=parsed_to) |
                        Q(funded_at__isnull=True, created_at__date__lte=parsed_to)
                    )

        ordering = self.request.query_params.get('ordering')
        allowed_ordering = {
            'created_at': 'created_at',
            '-created_at': '-created_at',
            'funded_at': 'funded_at',
            '-funded_at': '-funded_at',
            'total_amount': 'total_amount',
            '-total_amount': '-total_amount',
            'balance': 'balance',
            '-balance': '-balance',
            'status': 'status',
            '-status': '-status',
            'customer_name': 'customer__first_name',
            '-customer_name': '-customer__first_name',
        }
        if decline_reasons:
            qs = qs.order_by('-declined_at', '-created_at')
        elif ordering in allowed_ordering:
            qs = qs.order_by(allowed_ordering[ordering])

        return qs

    def get_queryset(self):
        return self._annotate_funding_failure(
            self._filtered_queryset(ignore_status=False)
        )

    @action(detail=False, methods=['get'], url_path='status-summary')
    def status_summary(self, request):
        """
        Full loan counts by status bucket for the current list filters.
        Ignores `status` so top cards stay a useful breakdown while other
        filters (search, province, AI, IBV, dates) still apply.
        """
        qs = self._filtered_queryset(ignore_status=True)
        defaulted_count = qs.filter(status='defaulted').count()
        by_status = {
            row['status']: row['count']
            for row in qs.values('status').annotate(count=Count('id'))
        }
        pending_funding_qs = self._exclude_active_funding(
            qs.filter(status='pending_funding')
        )
        approved_pending_signature_count = pending_funding_qs.filter(
            contract_signed_at__isnull=True,
        ).exclude(contracts__status='signed').count()
        pending_funding_count = pending_funding_qs.filter(
            Q(contract_signed_at__isnull=False) | Q(contracts__status='signed')
        ).distinct().count()
        funding_failed_count = pending_funding_qs.filter(
            Exists(self._failed_funding_exists())
        ).count()

        return Response({
            'ibv_pending': by_status.get('ibv_pending', 0),
            'pending': by_status.get('pending', 0),
            'pending_signature': by_status.get('pending_signature', 0),
            'pending_id': by_status.get('pending_id', 0),
            'approved_pending_signature': approved_pending_signature_count,
            'pending_funding': pending_funding_count,
            'funding_failed': funding_failed_count,
            'active': by_status.get('active', 0),
            'eft_active': qs.filter(Loan.active_status_filter('eft')).count(),
            'interac_active': qs.filter(Loan.active_status_filter('interac')).count(),
            'declined': by_status.get('human_declined', 0),
            'expired': by_status.get('expired', 0),
            'paid_off': by_status.get('paid_off', 0),
            'defaulted': defaulted_count,
            'stopped': by_status.get('stopped', 0),
        })

    # =====================================================
    # ACTIONS
    # =====================================================

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        loan = self.get_object()

        if loan.status not in ['ibv_pending', 'pending', 'pending_signature', 'pending_id']:
            return Response({'error': 'Only applications awaiting IBV, review, signature, or ID can be approved'}, status=400)

        from loans.ibv_policy import ibv_satisfied
        if not ibv_satisfied(loan):
            return Response({'error': 'IBV is mandatory for this application.'}, status=400)

        serializer = LoanApproveSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        bank_account_id = serializer.validated_data.get('bank_account_id')
        collections_account_id = serializer.validated_data.get('collections_account_id')
        if bank_account_id or collections_account_id:
            try:
                loan = FundingConfigurationService.configure(
                    loan,
                    eft_bank_account_id=bank_account_id,
                    collections_account_id=collections_account_id,
                    user=request.user,
                )
            except ValueError as exc:
                return Response({'error': str(exc)}, status=400)

        loan = LoanService.approve_loan(
            loan=loan,
            approved_by=request.user,
            source='human',
        )

        return Response(LoanSerializer(loan).data)

    @action(detail=True, methods=['post'], url_path='start-early-renewal')
    def start_early_renewal(self, request, pk=None):
        loan = self.get_object()
        from loans.renewal import eligible_early_renewal_loan

        eligible = eligible_early_renewal_loan(loan.customer)
        if eligible is None or eligible.id != loan.id:
            return Response(
                {'error': 'This loan is not eligible for early renewal.'},
                status=400,
            )
        raw_amount = request.data.get('requested_amount')
        if raw_amount in (None, ''):
            return Response(
                {'error': 'Choose the new loan amount.'},
                status=400,
            )
        try:
            requested_amount = LoanService.money(Decimal(str(raw_amount)))
        except Exception:
            return Response({'error': 'Enter a valid loan amount.'}, status=400)
        if requested_amount <= 0:
            return Response({'error': 'Enter a valid loan amount.'}, status=400)
        try:
            new_loan = LoanService.start_early_renewal(
                loan.customer,
                user=request.user,
                requested_amount=requested_amount,
            )
        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)
        return Response(LoanSerializer(new_loan).data, status=201)

    @action(detail=True, methods=['post'], url_path='start-renewal')
    def start_renewal(self, request, pk=None):
        loan = self.get_object()
        if loan.status != 'paid_off':
            return Response(
                {'error': 'A renewal without a balance transfer is only available after a loan is paid off.'},
                status=400,
            )
        raw_amount = request.data.get('requested_amount')
        if raw_amount in (None, ''):
            return Response({'error': 'Choose the new loan amount.'}, status=400)
        try:
            requested_amount = LoanService.money(Decimal(str(raw_amount)))
        except Exception:
            return Response({'error': 'Enter a valid loan amount.'}, status=400)
        try:
            new_loan = LoanService.start_paid_off_renewal(
                loan.customer,
                user=request.user,
                requested_amount=requested_amount,
            )
        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)
        return Response(LoanSerializer(new_loan).data, status=201)

    @action(detail=True, methods=['patch'], url_path='approved-amount')
    def update_approved_amount(self, request, pk=None):
        loan = self.get_object()

        serializer = LoanAmountUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            loan = LoanService.update_approved_amount(
                loan=loan,
                principal=serializer.validated_data['principal'],
                user=request.user,
                notes=serializer.validated_data.get('notes') or '',
            )
        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)

        return Response(LoanSerializer(loan).data)

    @action(detail=True, methods=['patch'], url_path='adjust-schedule')
    def adjust_schedule(self, request, pk=None):
        loan = self.get_object()

        serializer = LoanScheduleAdjustSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            LoanService.adjust_payment_schedule(
                loan=loan,
                calculation_mode=serializer.validated_data.get('calculation_mode', 'payment_amount'),
                payment_amount=serializer.validated_data.get('payment_amount'),
                number_of_payments=serializer.validated_data.get('number_of_payments'),
                frequency=serializer.validated_data['frequency'],
                start_date=serializer.validated_data['start_date'],
                user=request.user,
                notes=serializer.validated_data.get('notes') or '',
                month_days=serializer.validated_data.get('month_days'),
            )
        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)

        loan.refresh_from_db()
        return Response(LoanSerializer(loan).data)

    @action(detail=True, methods=['post'])
    def decline(self, request, pk=None):
        loan = self.get_object()

        if loan.status not in ['ibv_pending', 'pending', 'pending_signature', 'pending_id', 'pending_funding']:
            return Response({'error': 'Only pending loans can be declined'}, status=400)

        serializer = LoanDeclineSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        reason = serializer.validated_data['reason']
        comment = (serializer.validated_data.get('comment') or '').strip()
        combined_reason = f"{reason}\n{comment}".strip() if comment else reason

        loan = LoanService.decline_loan(
            loan=loan,
            reason=combined_reason,
            declined_by=request.user,
            source='human',
            reason_label=reason,
            comment=comment,
        )

        return Response(LoanSerializer(loan).data)

    @action(detail=True, methods=['post'], url_path='expire-unsigned-contract')
    def expire_unsigned_contract(self, request, pk=None):
        loan = self.get_object()
        comment = ''
        if isinstance(request.data, dict):
            comment = (request.data.get('comment') or '').strip()
        try:
            loan = LoanService.expire_unsigned_contract(
                loan=loan,
                expired_by=request.user,
                comment=comment,
            )
        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)
        return Response(LoanSerializer(loan).data)

    @action(
        detail=True,
        methods=['post'],
        url_path='revert-decline',
        permission_classes=[ManagerOrAdminPermission],
    )
    def revert_decline(self, request, pk=None):
        loan = self.get_object()

        if loan.status != 'human_declined':
            return Response(
                {'error': 'Only human-declined loans can be reverted to approve'},
                status=400,
            )

        notes = ''
        if isinstance(request.data, dict):
            notes = (request.data.get('notes') or '').strip()

        try:
            loan = LoanService.revert_decline_to_approve(
                loan=loan,
                approved_by=request.user,
                notes=notes or None,
            )
        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)

        return Response(LoanSerializer(loan).data)

    @action(detail=True, methods=['post'])
    def fund(self, request, pk=None):
        if not ManagerOrAdminPermission().has_permission(request, self):
            return Response(
                {'error': 'Only Manager or Admin can fund loans.'},
                status=403,
            )

        loan = self.get_object()

        from loans.zumrails import is_arrive_funded_loan
        serializer = LoanFundSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        method = serializer.validated_data['method']

        if is_arrive_funded_loan(loan) and method in ('eft', 'etransfer'):
            return Response(
                {
                    'error': (
                        'Arrive loans cannot be funded via EFT / e-Transfer. '
                        'Use Card Issuance.'
                    )
                },
                status=400,
            )

        if loan.status != 'pending_funding':
            return Response({'error': 'Only signed/approved loans can be funded'}, status=400)
        if not loan.contract_signed:
            return Response({'error': 'Contract must be signed before funding.'}, status=400)
        if loan.government_id_required and not loan.has_government_id:
            return Response({'error': 'Government ID must be uploaded before funding.'}, status=400)

        recommended_method = FundingMethodRecommendation.for_date()
        if is_arrive_funded_loan(loan):
            recommended_method = 'card_issuance'
        elif recommended_method == 'card_issuance':
            recommended_method = 'eft'
        selected_method = method
        if recommended_method and recommended_method != selected_method:
            if not serializer.validated_data.get('override_confirmed'):
                return Response({'error': 'Override confirmation required.'}, status=400)

        try:
            collections_account = None
            collections_account_id = serializer.validated_data.get('collections_account_id')
            if collections_account_id:
                collections_account = BankAccount.objects.get(
                    id=collections_account_id,
                    customer=loan.customer,
                )

            funded_payment = FundingService.initiate(
                loan=loan,
                method=selected_method,
                schedule_confirmed=serializer.validated_data['schedule_confirmed'],
                user=request.user,
                destination=serializer.validated_data.get('funding_destination') or None,
                collections_account=collections_account,
            )
        except BankAccount.DoesNotExist:
            return Response({'error': 'Collections account required'}, status=400)
        except ZumRailsRequestError as exc:
            return Response({'error': str(exc)}, status=502)
        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)

        loan.refresh_from_db()
        return Response({
            'loan': LoanSerializer(loan).data,
            'funded_payment': FundedPaymentSerializer(funded_payment).data,
        })

    @action(detail=True, methods=['post'], url_path='funding/initiate')
    def initiate_funding(self, request, pk=None):
        return self.fund(request, pk=pk)

    @action(detail=True, methods=['post'], url_path='funding/release-stuck')
    def release_stuck_funding(self, request, pk=None):
        """Release an unsubmitted stuck funding attempt so staff can fund again."""
        if not ManagerOrAdminPermission().has_permission(request, self):
            return Response(
                {'error': 'Only Manager or Admin can release stuck funding.'},
                status=403,
            )

        loan = self.get_object()
        try:
            funding = FundingService.release_stuck_funding(loan, user=request.user)
        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)

        loan.refresh_from_db()
        readiness = funding_configuration_ready(loan)
        return Response({
            'loan': LoanSerializer(loan).data,
            'funded_payment': FundedPaymentSerializer(funding).data,
            **readiness,
        })

    @action(detail=True, methods=['get'], url_path='funding/options')
    def funding_options(self, request, pk=None):
        loan = self.get_object()
        from loans.zumrails import FundingConfigurationService, is_arrive_funded_loan

        # Refresh Zum status/reason for in-flight funding so the UI shows the
        # webhook/API reason and unlocks Fund Customer after terminal failure.
        try:
            FundingService.sync_active_funding_from_zum(loan)
            loan.refresh_from_db()
        except Exception:
            pass

        # Align loan destinations with the primary bank the staff UI already shows
        # so Fund Customer is not stuck on "destination/collections required".
        try:
            loan = FundingConfigurationService.ensure_defaults(loan)
        except ValueError:
            pass

        recommended_method = FundingMethodRecommendation.for_date()
        if is_arrive_funded_loan(loan):
            recommended_method = 'card_issuance'
        elif recommended_method == 'card_issuance':
            recommended_method = 'eft'
        collections_account = loan.collections_account or loan.bank_account
        readiness = funding_configuration_ready(loan)
        try:
            disbursement = LoanService.disbursement_amount(loan)
        except ValueError:
            disbursement = loan.principal
        previous = getattr(loan, 'previous_loan', None)
        old_balance = None
        amount_deducted = None
        if previous is not None:
            from loans.renewal import settlement_amount
            amount_deducted = loan.renewal_payoff_amount
            if amount_deducted is None:
                amount_deducted = settlement_amount(previous)
            old_balance = amount_deducted
        return Response({
            'amount': disbursement,
            'principal': loan.principal,
            'previous_loan_id': str(previous.id) if previous else None,
            'old_balance': old_balance,
            'remaining_balance': old_balance,
            'amount_deducted': amount_deducted,
            'renewal_payoff_amount': loan.renewal_payoff_amount,
            'net_to_client': disbursement,
            'recommended_method': recommended_method,
            'selected_method': loan.funding_method,
            'funding_destination': loan.funding_destination,
            'collections_account': collections_account.id if collections_account else None,
            'schedule_confirmed': False,
            **readiness,
        })

    @action(detail=True, methods=['patch'], url_path='funding/configuration')
    def configure_funding(self, request, pk=None):
        loan = self.get_object()

        from loans.zumrails import is_arrive_funded_loan
        serializer = LoanFundingConfigurationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            # Arrive: only collections account is configurable (Card Issuance funds the card).
            if is_arrive_funded_loan(loan):
                loan = FundingConfigurationService.configure(
                    loan,
                    collections_account_id=serializer.validated_data.get('collections_account_id'),
                    user=request.user,
                )
            else:
                loan = FundingConfigurationService.configure(
                    loan,
                    emt_email=serializer.validated_data.get('emt_email'),
                    emt_source=serializer.validated_data.get('emt_source'),
                    eft_bank_account_id=serializer.validated_data.get('eft_bank_account_id'),
                    collections_account_id=serializer.validated_data.get('collections_account_id'),
                    user=request.user,
                )
        except BankAccount.DoesNotExist:
            return Response({'error': 'Selected account must belong to this customer.'}, status=400)
        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)

        readiness = funding_configuration_ready(loan)
        collections_account = loan.collections_account or loan.bank_account
        return Response({
            'loan_id': str(loan.id),
            'funding_destination': loan.funding_destination,
            'collections_account': collections_account.id if collections_account else None,
            **readiness,
        })

    @action(detail=True, methods=['post'], url_path='collections/initiate')
    def initiate_collection(self, request, pk=None):
        loan = self.get_object()

        serializer = CollectionInitiateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        payment = None
        payment_id = serializer.validated_data.get('payment_id')
        if payment_id:
            payment = Payment.objects.filter(id=payment_id, loan=loan).first()
            if not payment:
                return Response({'error': 'Payment not found for this loan'}, status=404)

        try:
            collection = CollectionService.initiate(
                loan=loan,
                amount=serializer.validated_data['amount'],
                payment=payment,
                user=request.user,
            )
        except ZumRailsRequestError as exc:
            return Response({'error': str(exc)}, status=502)
        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)

        return Response(CollectionPaymentSerializer(collection).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['patch'], url_path='collections-account')
    def update_collections_account(self, request, pk=None):
        loan = self.get_object()
        serializer = CollectionsAccountUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            account = BankAccount.objects.get(
                id=serializer.validated_data['bank_account_id'],
                customer=loan.customer,
            )
        except BankAccount.DoesNotExist:
            return Response({'error': 'Collections account must belong to this customer.'}, status=400)

        failed_payment_id = serializer.validated_data['failed_payment_id']
        failed_payment = CollectionPayment.objects.filter(id=failed_payment_id, loan=loan).first()
        if not failed_payment:
            return Response({'error': 'Failed payment not found for this loan'}, status=404)

        try:
            audit = CollectionService.change_account(
                loan=loan,
                new_account=account,
                failed_payment=failed_payment,
                user=request.user,
            )
        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)

        return Response(CollectionsAccountChangeAuditSerializer(audit).data)

    @action(detail=True, methods=['get'], url_path='collection-payments')
    def collection_payments(self, request, pk=None):
        loan = self.get_object()
        payments = loan.collection_payments.all().order_by('-initiated_at', '-created_at')
        return Response(CollectionPaymentSerializer(payments, many=True).data)

    @classmethod
    def _heal_returned_collection_items(cls, items):
        from .services import LoanService

        loan_ids = []
        seen = set()
        for item in items:
            loan_id = item.loan_id
            if loan_id in seen:
                continue
            seen.add(loan_id)
            loan_ids.append(loan_id)
        if not loan_ids:
            return
        loans = list(
            Loan.objects.filter(id__in=loan_ids)
            .select_related('customer', 'formula')
            .prefetch_related(
                'payments',
                'payments__collection_attempts',
                'collection_payments',
                'collection_payments__payment',
            )
        )
        try:
            LoanService.heal_missing_collection_failure_fees_for_loans(loans)
        except Exception:
            logger.exception(
                "Unable to apply missing NSF extras before listing collections"
            )

    @classmethod
    def _returned_collection_rows(cls, items):
        ids = [item.pk for item in items]
        refreshed = {
            row.pk: row
            for row in CollectionPayment.objects.filter(pk__in=ids).select_related(
                'loan',
                'loan__customer',
                'payment',
            )
        }
        ordered = [refreshed[item.pk] for item in items if item.pk in refreshed]
        return cls._with_collection_risk(
            [cls._collection_export_row(item) for item in ordered]
        )

    @action(detail=False, methods=['get'], url_path='returned-collections')
    def returned_collections(self, request):
        """Returned/failed collection attempts, filterable by returned date."""
        try:
            SettlementService.reconcile_missed_failures(local_only=True)
        except Exception:
            logger.exception("Unable to heal local collection failures before listing")
        qs = self._returned_collections_queryset(request)
        export = (request.query_params.get('export') or '').strip().lower() in (
            '1',
            'true',
            'yes',
            'csv',
        )
        if export:
            items = list(qs)
            self._heal_returned_collection_items(items)
            return Response(
                CollectionExportRowSerializer(
                    self._returned_collection_rows(items),
                    many=True,
                ).data
            )
        page = self.paginate_queryset(qs)
        if page is not None:
            self._heal_returned_collection_items(page)
            return self.get_paginated_response(
                CollectionExportRowSerializer(
                    self._returned_collection_rows(page),
                    many=True,
                ).data
            )
        items = list(qs)
        self._heal_returned_collection_items(items)
        return Response(
            CollectionExportRowSerializer(
                self._returned_collection_rows(items),
                many=True,
            ).data
        )

    @action(detail=False, methods=['get', 'patch'], url_path='collection-settings')
    def collection_settings(self, request):
        from .collection_policy import save_settings, settings_payload

        if request.method == 'GET':
            return Response(settings_payload())
        if not request.user.has_permission(4):
            return Response(
                {'error': 'Only managers can change collection stop settings.'},
                status=403,
            )
        serializer = CollectionSettingsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(
            save_settings(
                mode=serializer.validated_data['mode'],
                missed_count=serializer.validated_data.get('missed_count'),
            )
        )

    @action(detail=False, methods=['get', 'patch'], url_path='lending-settings')
    def lending_settings(self, request):
        lender = request.user.effective_lender

        if not request.user.has_permission(4):
            return Response(
                {'error': 'Only managers can access lending settings.'},
                status=403,
            )
        if request.method == 'GET':
            return Response(LoanService.lending_settings(lender))
        serializer = LendingSettingsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        with transaction.atomic():
            lender = Lender.objects.select_for_update().get(pk=lender.pk)
            was_required = lender.require_government_id
            for field, value in data.items():
                setattr(lender, field, value)
            lender.save(update_fields=[*data.keys(), 'updated_at'])
            if was_required and not lender.require_government_id:
                held_loans = Loan.objects.select_for_update().filter(
                    customer__lender=lender, status='pending_id',
                )
                for loan in held_loans:
                    loan.status = 'pending_funding' if loan.approved_at else 'pending'
                    loan.save(update_fields=['status', 'updated_at'])
                    loan.log_state_event(
                        event_type='id_requirement_disabled',
                        previous_status='pending_id', new_status=loan.status,
                        user=request.user,
                        notes='Government ID requirement disabled in lending settings.',
                    )
        return Response(LoanService.lending_settings(lender))

    @action(detail=False, methods=['get'], url_path='problematic-collections')
    def problematic_collections(self, request):
        """Active loans that need a manual collections review."""
        from .collection_policy import collection_risk_payload

        loans = (
            self._filtered_queryset(ignore_status=True, ignore_dates=True)
            .filter(status__in=['active', 'defaulted'])
            .filter(
                collection_payments__status__in=['failed', 'returned'],
            )
            .select_related('customer')
            .prefetch_related('collection_payments')
            .distinct()
            .order_by('-updated_at', '-created_at')
        )
        rows = []
        for loan in loans:
            risk = collection_risk_payload(loan)
            if not risk['is_problematic']:
                continue
            customer = loan.customer
            name = (
                f'{(customer.first_name or "").strip()} {(customer.last_name or "").strip()}'
            ).strip()
            rows.append({
                'loan_id': loan.id,
                'customer_id': customer.id,
                'customer_name': name or (customer.email or ''),
                'risk_label': risk['risk_label'],
                'balance': loan.balance,
                'returned_count': risk['returned_count'],
                'nsf_count': risk['nsf_count'],
                'stop_payment_count': risk['stop_payment_count'],
                'account_closed_count': risk['account_closed_count'],
            })
        return Response({'count': len(rows), 'results': rows})

    @action(detail=False, methods=['get'], url_path='defaulted-collections')
    def defaulted_collections(self, request):
        """Current defaulted loans with the latest missed collection details."""
        latest = CollectionPayment.objects.filter(
            loan_id=OuterRef('pk'),
        ).filter(
            self._returned_collection_q(),
        ).order_by('-returned_at', '-updated_at', '-created_at')
        loans = (
            self._filtered_queryset(ignore_status=True, ignore_dates=True)
            .filter(status='defaulted')
            .select_related('customer')
            .annotate(
                missed_amount=Subquery(latest.values('amount')[:1]),
                missed_reason=Subquery(latest.values('failure_reason')[:1]),
                missed_returned_at=Subquery(
                    latest.values('returned_at')[:1]
                ),
                missed_status=Subquery(latest.values('status')[:1]),
                missed_id=Subquery(latest.values('id')[:1]),
            )
            .order_by('-updated_at', '-created_at')
        )
        rows = []
        for loan in loans:
            customer = loan.customer
            name = (
                f'{(customer.first_name or "").strip()} {(customer.last_name or "").strip()}'
            ).strip()
            rows.append({
                'id': loan.missed_id,
                'loan_id': loan.id,
                'customer_id': customer.id,
                'customer_name': name or (customer.email or ''),
                'customer_email': customer.email or '',
                'customer_phone': customer.phone or '',
                **LoanViewSet._customer_source_fields(customer),
                'reason': loan.missed_reason or '',
                'missed_amount': loan.missed_amount,
                'balance': loan.balance,
                'returned_at': loan.missed_returned_at,
                'status': loan.missed_status or loan.status,
            })
        return Response(
            CollectionExportRowSerializer(self._with_collection_risk(rows), many=True).data
        )

    @action(detail=True, methods=['post'])
    def record_payment(self, request, pk=None):
        loan = self.get_object()

        if loan.status not in LoanService.STAFF_CREDIT_LOAN_STATUSES:
            return Response(
                {'error': 'Only collecting or stopped loans can record a received payment'},
                status=400,
            )

        serializer = RecordPaymentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            LoanService.record_payment(
                loan,
                serializer.validated_data['amount'],
                serializer.validated_data['type'],
                received_date=serializer.validated_data.get('received_date'),
                reference=serializer.validated_data.get('reference') or '',
                notes=serializer.validated_data.get('notes') or '',
                user=request.user,
            )
        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)

        loan.refresh_from_db()
        return Response(LoanSerializer(loan).data)

    @action(detail=True, methods=['post'], url_path='interac-arrangement')
    def interac_arrangement(self, request, pk=None):
        if not request.user.has_permission(2):
            return Response({'error': 'Agent permission is required.'}, status=403)
        loan = self.get_object()
        if request.data.get('confirmed') is not True:
            return Response({'error': 'Confirm that future payments will be made by Interac.'}, status=400)
        from .collection_state import interac_arrangement
        try:
            loan = interac_arrangement(loan, request.user)
        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)
        return Response(LoanSerializer(loan).data)

    @action(detail=True, methods=['post'], url_path='resume-eft')
    def resume_eft(self, request, pk=None):
        if not request.user.has_permission(2):
            return Response({'error': 'Agent permission is required.'}, status=403)
        loan = self.get_object()
        if request.data.get('confirmed') is not True:
            return Response({'error': 'Confirm that future payments will be collected by EFT.'}, status=400)
        serializer = LoanReactivateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        from .collection_state import resume_eft
        try:
            loan = resume_eft(loan, request.user, **serializer.validated_data)
        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)
        return Response(LoanSerializer(loan).data)

    @action(detail=True, methods=['post'])
    def apply_rebate(self, request, pk=None):
        loan = self.get_object()

        if loan.status not in ('active', 'defaulted'):
            return Response(
                {'error': 'Only collecting loans can receive a rebate'},
                status=400,
            )

        serializer = ApplyRebateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            LoanService.apply_rebate(
                loan,
                serializer.validated_data['amount'],
                reason=serializer.validated_data.get('reason') or 'nsf_discount',
                applied_date=serializer.validated_data.get('applied_date'),
                notes=serializer.validated_data.get('notes') or '',
                user=request.user,
            )
        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)

        loan.refresh_from_db()
        return Response(LoanSerializer(loan).data)

    @action(detail=True, methods=['post'])
    def mark_defaulted(self, request, pk=None):
        loan = self.get_object()

        if loan.status not in ('active', 'defaulted'):
            return Response(
                {'error': 'Only collecting loans can be stopped'},
                status=400,
            )

        loan.mark_stopped(user=request.user, notes='Staff stopped collections')

        return Response(LoanSerializer(loan).data)

    @action(detail=True, methods=['post'])
    def reactivate(self, request, pk=None):
        loan = self.get_object()

        if loan.status != 'stopped':
            return Response({'error': 'Only stopped loans can be reactivated'}, status=400)

        serializer = LoanReactivateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            with transaction.atomic():
                loan = Loan.objects.select_for_update().get(pk=loan.pk)
                if loan.status != 'stopped':
                    raise ValueError('Only stopped loans can be reactivated')
                if loan.collection_payments.filter(status='processing').exists():
                    raise ValueError('Resolve processing collections before reactivating the loan.')
                loan.reactivate(
                    user=request.user,
                    notes=serializer.validated_data.get('notes', '')
                )
                LoanService.adjust_payment_schedule(
                    loan=loan,
                    calculation_mode='payment_amount',
                    payment_amount=serializer.validated_data['payment_amount'],
                    frequency=serializer.validated_data['frequency'],
                    start_date=serializer.validated_data['start_date'],
                    user=request.user,
                    notes=serializer.validated_data.get('notes') or '',
                    month_days=serializer.validated_data.get('month_days'),
                    preserve_totals=True,
                )
        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)

        loan.refresh_from_db()
        return Response(LoanSerializer(loan).data)

    @action(detail=True, methods=['get'], url_path='account-history')
    def account_history(self, request, pk=None):
        from .accounting import account_payload
        return Response(account_payload(self.get_object()))

    @action(detail=True, methods=['get'], url_path='interest-breakdown')
    def interest_breakdown(self, request, pk=None):
        loan = self.get_object()
        LoanService.heal_missing_collection_failure_fees_for_loans([loan])
        loan.refresh_from_db()
        as_of_param = request.query_params.get('as_of')
        as_of = parse_date(as_of_param) if as_of_param else None
        return Response(LoanService.get_interest_breakdown(loan, as_of_date=as_of))

    @action(detail=True, methods=['get'])
    def state_events(self, request, pk=None):
        loan = self.get_object()
        events = loan.state_events.select_related('created_by').all()
        return Response(LoanStateEventSerializer(events, many=True).data)
    @action(detail=True, methods=['get'], url_path='funded-payments')
    def funded_payments(self, request, pk=None):
        loan = self.get_object()
        funded_payments = loan.funded_payments.all().order_by('-initiated_at', '-created_at')
        return Response(FundedPaymentSerializer(funded_payments, many=True).data)

    @action(detail=True, methods=['post'], url_path='trustee-statement')
    def trustee_statement(self, request, pk=None):
        loan = self.get_object()
        serializer = TrusteeStatementSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        fees = serializer.validated_data.get('fees') or []
        pdf = build_trustee_statement_pdf(loan, fees)
        filename = f"statement-{str(loan.id)[:8]}.pdf"
        response = HttpResponse(pdf.getvalue(), content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response

    @action(detail=False, methods=['post'], url_path='settlement/process')
    def process_settlement(self, request):
        completed = SettlementService.process_due()
        return Response({'completed': completed})
    # =====================================================
    # DASHBOARD ANALYTICS
    # =====================================================

    @action(detail=False, methods=['get'], url_path='dashboard/analytics')
    def dashboard_analytics(self, request):

        date_from = parse_date(request.query_params.get('date_from')) if request.query_params.get('date_from') else None
        date_to = parse_date(request.query_params.get('date_to')) if request.query_params.get('date_to') else None
        source = (request.query_params.get('source') or '').strip().lower()

        lender = request.user.effective_lender
        events = LoanStateEvent.objects.filter(loan__customer__lender=lender)
        loans = Loan.objects.filter(customer__lender=lender)

        if source in ('arrive', 'organic', 'alphaloans', 'list'):
            events = events.filter(loan__customer__source=source)
            loans = loans.filter(customer__source=source)

        if date_from:
            events = events.filter(created_at__date__gte=date_from)
        if date_to:
            events = events.filter(created_at__date__lte=date_to)

        received_loans = loans
        approved_loans = loans.filter(approved_at__isnull=False)
        funded_loans = loans.filter(funded_at__isnull=False)
        if date_from:
            received_loans = received_loans.filter(created_at__date__gte=date_from)
            approved_loans = approved_loans.filter(approved_at__date__gte=date_from)
            funded_loans = funded_loans.filter(funded_at__date__gte=date_from)
        if date_to:
            received_loans = received_loans.filter(created_at__date__lte=date_to)
            approved_loans = approved_loans.filter(approved_at__date__lte=date_to)
            funded_loans = funded_loans.filter(funded_at__date__lte=date_to)

        def loans_with_event(event_type):
            # Count a loan once per period, on its first matching transition.
            # updated_at changes for unrelated edits and is not a transition date.
            first_event = events.filter(
                loan_id=OuterRef('pk'), event_type=event_type,
            ).order_by('created_at').values('created_at')[:1]
            return loans.annotate(period_event_at=Subquery(first_event)).filter(
                period_event_at__isnull=False,
            )

        defaulted_loans = loans_with_event('defaulted')
        declined_loans = loans_with_event('human_declined')
        paid_off_loans = loans_with_event('paid_off')
        reactivated_loans = loans_with_event('reactivated')

        def series(qs, date_field='created_at'):
            return list(
                qs.annotate(date=TruncDate(date_field))
                .values('date')
                .annotate(value=Count('id'))
                .order_by('date')
            )

        funded_payments = FundedPayment.objects.filter(loan__customer__lender=lender)
        processing_collections = CollectionPayment.objects.filter(
            loan__customer__lender=lender, status='processing',
        )
        completed_collections = CollectionPayment.objects.filter(
            loan__customer__lender=lender, status='completed',
        ).annotate(
            completed_date=TruncDate(Coalesce('settled_at', 'updated_at'))
        )
        resolved_payments = Payment.objects.filter(
            loan__customer__lender=lender,
            type='scheduled',
            status__in=('completed', 'nsf', 'failed'),
            processed_at__isnull=False,
        )

        if source in ('arrive', 'organic', 'alphaloans', 'list'):
            funded_payments = funded_payments.filter(loan__customer__source=source)
            processing_collections = processing_collections.filter(loan__customer__source=source)
            completed_collections = completed_collections.filter(loan__customer__source=source)
            resolved_payments = resolved_payments.filter(loan__customer__source=source)

        if date_from:
            funded_payments = funded_payments.filter(initiated_at__date__gte=date_from)
            processing_collections = processing_collections.filter(initiated_at__date__gte=date_from)
            completed_collections = completed_collections.filter(completed_date__gte=date_from)
            resolved_payments = resolved_payments.filter(processed_at__date__gte=date_from)
        if date_to:
            funded_payments = funded_payments.filter(initiated_at__date__lte=date_to)
            processing_collections = processing_collections.filter(initiated_at__date__lte=date_to)
            completed_collections = completed_collections.filter(completed_date__lte=date_to)
            resolved_payments = resolved_payments.filter(processed_at__date__lte=date_to)

        # Numerator is a subset of the denominator with identical date semantics.
        # Pending/future payments, manual receipts and rebates are not PAD outcomes.
        resolved_payments_count = resolved_payments.count()
        nsf_payments_count = resolved_payments.filter(status='nsf').count()
        nsf_ratio = round((nsf_payments_count / resolved_payments_count) * 100, 2) if resolved_payments_count else 0
        nsf_series = [
            {
                'date': row['date'],
                'value': round(row['nsf_count'] / row['resolved_count'] * 100, 2),
                'nsf_count': row['nsf_count'],
                'sent_count': row['resolved_count'],  # Compatibility alias.
                'resolved_count': row['resolved_count'],
            }
            for row in resolved_payments.order_by().annotate(date=TruncDate('processed_at'))
            .values('date').annotate(
                resolved_count=Count('id'), nsf_count=Count('id', filter=Q(status='nsf')),
            ).order_by('date')
        ]

        funded_series = funded_payments \
            .annotate(date=TruncDate('initiated_at')) \
            .values('date') \
            .annotate(value=Sum('amount')) \
            .order_by('date')

        processing_collection_series = processing_collections \
            .annotate(date=TruncDate('initiated_at')) \
            .values('date') \
            .annotate(value=Sum('amount')) \
            .order_by('date')

        completed_collection_series = completed_collections \
            .values('completed_date') \
            .annotate(value=Sum('amount')) \
            .order_by('completed_date')
        completed_collection_series = [
            {"date": item["completed_date"], "value": item["value"]}
            for item in completed_collection_series
        ]

        processing_collection_total = processing_collections.aggregate(total=Sum('amount'))['total'] or 0
        completed_collection_total = completed_collections.aggregate(total=Sum('amount'))['total'] or 0

        received_arrive = received_loans.filter(customer__source='arrive')
        received_organic = received_loans.exclude(customer__source__in=('arrive', 'alphaloans', 'list'))
        received_alphaloans = received_loans.filter(customer__source='alphaloans')
        received_list = received_loans.filter(customer__source='list')

        current_loans = loans
        current_customers = Customer.objects.filter(lender=lender)
        if source in ('arrive', 'organic', 'alphaloans', 'list'):
            current_customers = current_customers.filter(source=source)

        # Lifecycle totals and their daily series use the same distinct loans.
        totals = {
            "funded_payments_amount": str(funded_payments.aggregate(total=Sum('amount'))['total'] or 0),
            "processing_collection_payments_amount": str(processing_collection_total),
            "completed_collection_payments_amount": str(completed_collection_total),
            "collected_payments_amount": str(completed_collection_total),
            "received_applications_count": received_loans.count(),
            "received_arrive_count": received_arrive.count(),
            "received_organic_count": received_organic.count(),
            "received_alphaloans_count": received_alphaloans.count(),
            "received_list_count": received_list.count(),
            "approved_loans_count": approved_loans.count(),
            "declined_loans_count": declined_loans.count(),
            "funded_loans_count": funded_loans.count(),
            "paid_off_loans_count": paid_off_loans.count(),
            "defaulted_loans_count": defaulted_loans.count(),
            "reactivated_loans_count": reactivated_loans.count(),
            "current_active_loans_count": current_loans.filter(status='active').count(),
            "current_defaulted_loans_count": current_loans.filter(status='defaulted').count(),
            "current_pending_loans_count": current_loans.filter(
                status__in=('ibv_pending', 'pending', 'pending_signature', 'pending_id'),
            ).count(),
            "current_customers_count": current_customers.count(),
            "current_active_customers_count": current_customers.filter(
                loans__status='active',
            ).distinct().count(),
            "nsf_payments_count": nsf_payments_count,
            "sent_payments_count": resolved_payments_count,  # Compatibility alias.
            "resolved_payments_count": resolved_payments_count,
            "nsf_ratio": nsf_ratio,
        }

        return Response({
            "period": {
                "date_from": date_from,
                "date_to": date_to,
                "source": source or "all",
            },
            "totals": totals,
            "series": {
                "funded_payments_amount": funded_series,
                "processing_collection_payments_amount": processing_collection_series,
                "completed_collection_payments_amount": completed_collection_series,
                "collected_payments_amount": completed_collection_series,
                "received_applications_count": series(received_loans, 'created_at'),
                "received_arrive_count": series(received_arrive, 'created_at'),
                "received_organic_count": series(received_organic, 'created_at'),
                "received_alphaloans_count": series(received_alphaloans, 'created_at'),
                "received_list_count": series(received_list, 'created_at'),
                "approved_loans_count": series(approved_loans, 'approved_at'),
                "declined_loans_count": series(declined_loans, 'period_event_at'),
                "funded_loans_count": series(funded_loans, 'funded_at'),
                "paid_off_loans_count": series(paid_off_loans, 'period_event_at'),
                "defaulted_loans_count": series(defaulted_loans, 'period_event_at'),
                "reactivated_loans_count": series(reactivated_loans, 'period_event_at'),
                "nsf_ratio": nsf_series,
            },
        })

    @action(detail=False, methods=['get'], url_path='report-types')
    def report_types(self, request):
        from .reports import list_report_types

        return Response({'results': list_report_types()})

    @action(detail=False, methods=['get'], url_path='reports')
    def reports(self, request):
        from .reports import REPORT_TYPE_IDS, run_report

        report_type = (request.query_params.get('report_type') or '').strip()
        if report_type not in REPORT_TYPE_IDS:
            return Response({'error': 'Unknown report type.'}, status=400)

        date_from = (
            parse_date(request.query_params.get('date_from'))
            if request.query_params.get('date_from')
            else None
        )
        date_to = (
            parse_date(request.query_params.get('date_to'))
            if request.query_params.get('date_to')
            else None
        )
        source = (request.query_params.get('source') or '').strip().lower()
        province = (request.query_params.get('province') or '').strip()
        status = (request.query_params.get('status') or '').strip()
        ai_decision = (request.query_params.get('ai_decision') or '').strip()
        ibv_status = (request.query_params.get('ibv_status') or '').strip()
        return Response(
            run_report(
                report_type,
                date_from=date_from,
                date_to=date_to,
                source=source,
                province=province or None,
                status=status or None,
                ai_decision=ai_decision or None,
                ibv_status=ibv_status or None,
            )
        )


# =====================================================
# PAYMENTS
# =====================================================

class PaymentViewSet(viewsets.ModelViewSet):
    queryset = Payment.objects.select_related('loan', 'loan__customer', 'created_by')
    serializer_class = PaymentSerializer
    permission_classes = [StaffOnlyPermission]

    def get_serializer_class(self):
        if self.action == 'create':
            return PaymentCreateSerializer
        if self.action in ('update', 'partial_update'):
            return PaymentScheduleItemUpdateSerializer
        return PaymentSerializer

    def update(self, request, *args, **kwargs):
        return self._update_schedule_item(request)

    def partial_update(self, request, *args, **kwargs):
        return self._update_schedule_item(request)

    def _update_schedule_item(self, request):
        payment = self.get_object()
        serializer = PaymentScheduleItemUpdateSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        try:
            payment = LoanService.update_scheduled_payment(
                payment,
                scheduled_date=serializer.validated_data.get('scheduled_date'),
                amount=serializer.validated_data.get('amount'),
                user=request.user,
            )
        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)
        return Response(PaymentSerializer(payment).data)

    def destroy(self, request, *args, **kwargs):
        payment = self.get_object()
        if (
            payment.status in ('failed', 'nsf')
            or LoanService.is_collection_failure_extra_payment(payment)
            or LoanService.is_deferral_fee_payment(payment)
        ):
            return Response(
                {
                    'error': (
                        'Failed payments, deferral fees, NSF fees, and extra interest '
                        'cannot be removed from the schedule.'
                    )
                },
                status=400,
            )
        return super().destroy(request, *args, **kwargs)

    @action(detail=True, methods=['post'])
    def defer(self, request, pk=None):
        """Move installment to schedule end and add a scheduled $35 fee payment."""
        payment = self.get_object()
        serializer = PaymentDeferSerializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)
        try:
            payment, fee_payment = LoanService.defer_scheduled_payment(
                payment,
                user=request.user,
            )
        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)
        return Response({
            'payment': PaymentSerializer(payment).data,
            'deferral_fee': PaymentSerializer(fee_payment).data,
        })

    @action(detail=True, methods=['post'], url_path='revert-recorded')
    def revert_recorded(self, request, pk=None):
        payment = self.get_object()
        try:
            LoanService.revert_recorded_payment(payment, user=request.user)
        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)
        payment.loan.refresh_from_db()
        return Response(LoanSerializer(payment.loan).data)

    @action(detail=True, methods=['patch'], url_path='update-recorded')
    def update_recorded(self, request, pk=None):
        payment = self.get_object()
        serializer = RecordedPaymentUpdateSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        try:
            LoanService.update_recorded_payment(
                payment,
                amount=serializer.validated_data.get('amount'),
                received_date=serializer.validated_data.get('received_date'),
                user=request.user,
            )
        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)
        payment.loan.refresh_from_db()
        return Response(LoanSerializer(payment.loan).data)

    @action(detail=True, methods=['post'], url_path='mark-paid')
    def mark_paid(self, request, pk=None):
        """Mark a $35 deferral-fee payment as paid (Interac or manual)."""
        payment = self.get_object()
        serializer = PaymentMarkPaidSerializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)
        try:
            payment = LoanService.mark_deferral_fee_paid(
                payment,
                method=serializer.validated_data.get('method') or 'etransfer',
                reference=serializer.validated_data.get('reference') or '',
                user=request.user,
            )
        except ValueError as exc:
            return Response({'error': str(exc)}, status=400)
        return Response(PaymentSerializer(payment).data)

    @action(detail=True, methods=['post'])
    def complete(self, request, pk=None):
        payment = self.get_object()
        if blocked := _paid_off_block(payment):
            return blocked
        payment.complete(user=request.user)
        return Response(PaymentSerializer(payment).data)

    @action(detail=True, methods=['post'])
    def fail(self, request, pk=None):
        payment = self.get_object()
        if blocked := _paid_off_block(payment):
            return blocked
        payment.fail(request.data.get('reason', ''))
        return Response(PaymentSerializer(payment).data)

    @action(detail=True, methods=['post'])
    def nsf(self, request, pk=None):
        payment = self.get_object()
        if blocked := _paid_off_block(payment):
            return blocked
        processing = payment.collection_attempts.filter(status='processing').first()
        if processing:
            from .zumrails import apply_collection_failure

            apply_collection_failure(
                processing,
                reason=(
                    request.data.get('reason')
                    or processing.failure_reason
                    or payment.failure_reason
                    or 'Non-sufficient funds'
                ),
                status='failed',
            )
        else:
            if payment.status not in ('failed', 'nsf', 'cancelled'):
                payment.mark_nsf()
            LoanService.apply_missing_collection_failure_fees(
                payment.loan,
                create_missing_collections=True,
            )
        payment.refresh_from_db()
        return Response(PaymentSerializer(payment).data)


def _paid_off_block(payment):
    """Rows of a paid-off loan cannot be completed, failed or charged an NSF fee."""
    if payment.loan.status == 'paid_off':
        return Response(
            {'error': 'This loan is paid off; its payments can no longer be completed, failed or marked NSF.'},
            status=400,
        )
    return None


def _parse_holiday_csv(uploaded_file):
    import csv
    import io

    text = uploaded_file.read()
    if isinstance(text, bytes):
        text = text.decode('utf-8-sig')
    reader = csv.DictReader(io.StringIO(text))
    rows = []
    for row in reader:
        date_value = (row.get('date') or row.get('Date') or '').strip()
        name_value = (row.get('name') or row.get('Name') or '').strip()
        if date_value and name_value:
            rows.append({'date': date_value, 'name': name_value})
    return rows


class BankHolidayViewSet(viewsets.ModelViewSet):
    """Year-based bank holiday calendar for 2026–2031."""

    queryset = BankHoliday.objects.all()
    serializer_class = BankHolidaySerializer
    permission_classes = [StaffOnlyPermission]
    http_method_names = ['get', 'post', 'delete', 'head', 'options']

    def get_queryset(self):
        qs = super().get_queryset()
        year = self.request.query_params.get('year')
        if year:
            try:
                qs = qs.filter(date__year=int(year))
            except (TypeError, ValueError):
                qs = qs.none()
        return qs

    def create(self, request, *args, **kwargs):
        from .business_calendar import (
            MANAGED_HOLIDAY_YEARS,
            holiday_write_block_message,
            holiday_writes_blocked,
        )

        if holiday_writes_blocked():
            return Response({'error': holiday_write_block_message()}, status=400)

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        holiday_date = serializer.validated_data['date']
        if holiday_date.year not in MANAGED_HOLIDAY_YEARS:
            return Response(
                {
                    'error': (
                        f'Holiday date must fall in {MANAGED_HOLIDAY_YEARS[0]}–'
                        f'{MANAGED_HOLIDAY_YEARS[-1]}.'
                    )
                },
                status=400,
            )
        try:
            serializer.save(created_by=request.user)
        except IntegrityError:
            return Response(
                {'error': 'This date is already on the bank holiday calendar.'},
                status=400,
            )
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=['get'])
    def calendar(self, request):
        from django.conf import settings as django_settings

        from .business_calendar import (
            BUSINESS_TIMEZONE_NAME,
            INSTRUCTION_SEND_TIME,
            MANAGED_HOLIDAY_YEARS,
            MIN_UPLOAD_YEARS,
            holiday_writes_blocked,
        )

        holidays = list(BankHoliday.objects.order_by('date'))
        by_year = {year: [] for year in MANAGED_HOLIDAY_YEARS}
        for holiday in holidays:
            if holiday.date.year in by_year:
                by_year[holiday.date.year].append(BankHolidaySerializer(holiday).data)
        years = [
            {
                'year': year,
                'count': len(by_year[year]),
                'holidays': by_year[year],
            }
            for year in MANAGED_HOLIDAY_YEARS
        ]
        blocked = holiday_writes_blocked()
        return Response({
            'timezone': getattr(django_settings, 'TIME_ZONE', BUSINESS_TIMEZONE_NAME),
            'instruction_send_time': INSTRUCTION_SEND_TIME.strftime('%H:%M'),
            'managed_years': list(MANAGED_HOLIDAY_YEARS),
            'min_upload_years': MIN_UPLOAD_YEARS,
            'uploads_blocked': blocked,
            'uploads_blocked_reason': (
                'Bank holiday calendars cannot be uploaded on January 1.'
                if blocked else None
            ),
            'years': years,
        })

    @action(detail=False, methods=['post'])
    def upload(self, request):
        from .business_calendar import (
            MANAGED_HOLIDAY_YEARS,
            MIN_UPLOAD_YEARS,
            holiday_write_block_message,
            holiday_writes_blocked,
        )

        if holiday_writes_blocked():
            return Response({'error': holiday_write_block_message()}, status=400)

        raw_holidays = request.data.get('holidays')
        if raw_holidays is None and request.FILES.get('file'):
            raw_holidays = _parse_holiday_csv(request.FILES['file'])
        if not isinstance(raw_holidays, list) or not raw_holidays:
            return Response(
                {'error': 'Upload a list of holidays with date and name.'},
                status=400,
            )

        serializer = BankHolidayUploadRowSerializer(data=raw_holidays, many=True)
        serializer.is_valid(raise_exception=True)
        rows = serializer.validated_data
        years = {row['date'].year for row in rows}
        if any(year not in MANAGED_HOLIDAY_YEARS for year in years):
            return Response(
                {
                    'error': (
                        f'Holiday dates must fall in {MANAGED_HOLIDAY_YEARS[0]}–'
                        f'{MANAGED_HOLIDAY_YEARS[-1]}.'
                    )
                },
                status=400,
            )
        if len(years) < MIN_UPLOAD_YEARS:
            return Response(
                {
                    'error': (
                        f'Uploading a holiday calendar must cover at least '
                        f'{MIN_UPLOAD_YEARS} years.'
                    )
                },
                status=400,
            )

        created = 0
        updated = 0
        for row in rows:
            _, was_created = BankHoliday.objects.update_or_create(
                date=row['date'],
                defaults={'name': row['name'], 'created_by': request.user},
            )
            if was_created:
                created += 1
            else:
                updated += 1
        return Response({
            'created': created,
            'updated': updated,
            'years': sorted(years),
        })
