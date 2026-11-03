from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from .models import User, Customer, GlobalSetting, CustomerDocument, Lender


@admin.register(Lender)
class LenderAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "slug",
        "primary_domain",
        "nsf_fee_amount",
        "brokerage_percent",
        "interest_percent",
        "payment_application_order",
        "renewals_enabled",
        "is_active",
        "updated_at",
    )
    list_filter = ("is_active", "updated_at")
    search_fields = ("name", "slug", "primary_domain")
    readonly_fields = ("id", "created_at", "updated_at")

@admin.register(GlobalSetting)
class GlobalSettingAdmin(admin.ModelAdmin):
    list_display = ("key", "value", "is_secret", "updated_at")
    search_fields = ("key", "value", "description")
    list_filter = ("is_secret", "updated_at")
    readonly_fields = ("created_at", "updated_at")

@admin.register(User)
class UserAdmin(BaseUserAdmin):
    # Added 'user_type' to the list so you can see it at a glance
    list_display = ("email", "full_name", "lender", "user_type", "permission_level", "is_staff", "is_active")
    list_filter = ("lender", "user_type", "permission_level", "is_staff", "is_superuser", "is_active")
    search_fields = ("email", "full_name", "phone")
    ordering = ("email",)
    readonly_fields = ("created_at", "updated_at", "last_login")

    fieldsets = (
        (None, {"fields": ("email", "password")}),
        ("Personal info", {"fields": ("lender", "full_name", "phone")}),
        (
            "Permissions",
            {
                "fields": (
                    "user_type",  # Added this so you can manually fix your account
                    "permission_level",
                    "is_active",
                    "is_staff",
                    "is_superuser",
                    "groups",
                    "user_permissions",
                )
            },
        ),
        ("Important dates", {"fields": ("last_login", "created_at", "updated_at")}),
    )

    add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": ("email", "lender", "full_name", "password1", "password2", "user_type", "permission_level"),
            },
        ),
    )

@admin.register(Customer)
class CustomerAdmin(admin.ModelAdmin):
    list_display = ("full_name", "email", "lender", "phone", "province", "status", "source", "created_at")
    list_filter = ("lender", "status", "province", "source", "created_at")
    search_fields = (
        "first_name",
        "last_name",
        "email",
        "phone",
        "arrive_application_id",
        "arrive_zum_user_id",
        "arrive_event_id",
    )
    ordering = ("-created_at",)
    readonly_fields = ("id", "created_at", "updated_at")
    fieldsets = (
        (None, {
            "fields": (
                "id",
                "lender",
                "portal_user",
                "first_name",
                "last_name",
                "email",
                "phone",
                "phone_normalized",
                "status",
                "source",
            ),
        }),
        ("Arrive linkage", {
            "fields": (
                "arrive_application_id",
                "arrive_zum_user_id",
                "arrive_zum_user_card_id",
                "arrive_event_id",
            ),
        }),
        ("Onboarding", {
            "fields": (
                "onboarding_stage",
                "banking_verified",
                "ibv_source",
                "ibv_refill_requested",
                "references_completed",
                "contract_completed",
                "phone_verified",
                "requested_loan_amount",
            ),
        }),
        ("Timestamps", {"fields": ("created_at", "updated_at")}),
    )


@admin.register(CustomerDocument)
class CustomerDocumentAdmin(admin.ModelAdmin):
    list_display = ("id", "customer", "document_type", "original_filename", "created_at")
    list_filter = ("document_type", "created_at")
    search_fields = ("customer__first_name", "customer__last_name", "customer__email", "original_filename")
    readonly_fields = ("id", "created_at")
    raw_id_fields = ("customer", "uploaded_by")
