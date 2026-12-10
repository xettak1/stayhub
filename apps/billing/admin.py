from django.contrib import admin

from .models import Expense, Invoice, InvoiceLine, Payment


class PaymentInline(admin.TabularInline):
    model = Payment
    extra = 0
    fields = ("amount", "method", "status", "provider_reference", "payment_date")
    readonly_fields = fields
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False  # record payments from Invoices & Payments so bookings get confirmed


class InvoiceLineInline(admin.TabularInline):
    """Bill lines are written by the booking rules (apps/billing/ledger.py), so they are read-only here."""
    model = InvoiceLine
    extra = 0
    fields = ("service_date", "kind", "description", "quantity", "unit_price", "amount", "created_by")
    readonly_fields = fields
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Invoice)
class InvoiceAdmin(admin.ModelAdmin):
    list_display = ("id", "reservation", "hotel", "total_amount", "amount_paid", "balance_due", "status", "issue_date")
    list_filter = ("status", "hotel")
    search_fields = ("id", "reservation__guest__guest_name", "reservation__guest__guest_email")
    list_select_related = ("reservation__guest", "hotel")
    inlines = (InvoiceLineInline, PaymentInline)
    # Paid/partial status is computed from payments.
    readonly_fields = ("status",)


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    list_display = ("id", "invoice", "amount", "method", "status", "provider_reference", "payment_date")
    list_filter = ("status", "method", "hotel")
    search_fields = ("provider_reference", "invoice__id")
    list_select_related = ("invoice",)
    readonly_fields = ("provider_response",)


@admin.register(Expense)
class ExpenseAdmin(admin.ModelAdmin):
    list_display = ("expense_date", "hotel", "category", "description", "vendor", "amount", "recorded_by")
    list_filter = ("category", "hotel")
    search_fields = ("description", "vendor", "reference")
    date_hierarchy = "expense_date"
