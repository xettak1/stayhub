from django.contrib import admin

from .models import Invoice, Payment


class PaymentInline(admin.TabularInline):
    model = Payment
    extra = 0
    fields = ("amount", "method", "status", "provider_reference", "payment_date")
    readonly_fields = fields
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False  # record payments from Invoices & Payments so bookings get confirmed


@admin.register(Invoice)
class InvoiceAdmin(admin.ModelAdmin):
    list_display = ("id", "reservation", "hotel", "total_amount", "amount_paid", "balance_due", "status", "issue_date")
    list_filter = ("status", "hotel")
    search_fields = ("id", "reservation__guest__guest_name", "reservation__guest__guest_email")
    list_select_related = ("reservation__guest", "hotel")
    inlines = (PaymentInline,)
    # Paid/partial status is computed from payments.
    readonly_fields = ("status",)


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    list_display = ("id", "invoice", "amount", "method", "status", "provider_reference", "payment_date")
    list_filter = ("status", "method", "hotel")
    search_fields = ("provider_reference", "invoice__id")
    list_select_related = ("invoice",)
    readonly_fields = ("provider_response",)
