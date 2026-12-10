from django.db import models


class Invoice(models.Model):
    """
    The financial bill for a reservation.

    OneToOneField means one reservation gets exactly one invoice —
    not zero, not two. It is a stricter version of ForeignKey.

    total_amount is the full bill (room nights + services).
    status tracks whether it has been paid.

    Individual payment transactions are in the Payment model below,
    which allows a guest to pay in instalments (partial payments).
    """

    class InvoiceStatus(models.TextChoices):
        UNPAID  = "unpaid",  "Unpaid"
        PARTIAL = "partial", "Partially Paid"
        PAID    = "paid",    "Paid"
        VOID    = "void",    "Void"

    # OneToOneField = a ForeignKey with unique=True
    # Each reservation can only have ONE invoice
    hotel = models.ForeignKey("hotels.Hotel", on_delete=models.CASCADE, null=True, blank=True, related_name="invoices")
    reservation  = models.OneToOneField(
        "reservations.Reservation",
        on_delete=models.CASCADE,
        related_name="invoice",
    )
    total_amount = models.DecimalField(max_digits=10, decimal_places=2)
    issue_date   = models.DateTimeField(auto_now_add=True)
    status       = models.CharField(
        max_length=20,
        choices=InvoiceStatus.choices,
        default=InvoiceStatus.UNPAID,
    )

    class Meta:
        db_table = "invoice"

    def __str__(self):
        return f"Invoice {self.number} [{self.status}]"

    @property
    def number(self):
        """What appears on the bill: INV-<year><month>-<serial>, e.g. INV-2612-00042."""
        issued = self.issue_date.strftime("%y%m") if self.issue_date else "0000"
        return f"INV-{issued}-{self.pk or 0:05d}"

    # ── Computed helpers (no extra DB column needed) ─────────
    @property
    def amount_paid(self):
        """Sum of the successful payments made against this invoice."""
        return (
            self.payments.filter(status="success").aggregate(total=models.Sum("amount"))["total"] or 0
        )

    @property
    def balance_due(self):
        """How much the guest still owes."""
        return self.total_amount - self.amount_paid


class Payment(models.Model):
    """
    A single payment transaction against an invoice.

    WHY separate from Invoice:
    A guest might pay GH₵500 now and GH₵300 later (partial payment).
    Each transaction is one row here — the Invoice's status is
    updated separately once the full amount is covered.

    Multiple Payment rows can point to the same Invoice (many-to-one).
    """

    class PaymentMethod(models.TextChoices):
        CASH          = "Cash",          "Cash"
        CARD          = "Card",          "Card"
        MOBILE_MONEY  = "Mobile_Money",  "Mobile Money"
        BANK_TRANSFER = "Bank_Transfer", "Bank Transfer"
        PAYSTACK      = "Paystack",      "Paystack"

    class PaymentStatus(models.TextChoices):
        PENDING   = "pending",   "Pending"
        SUCCESS   = "success",   "Success"
        FAILED    = "failed",    "Failed"

    hotel = models.ForeignKey("hotels.Hotel", on_delete=models.CASCADE, null=True, blank=True, related_name="payments")
    invoice      = models.ForeignKey(
        Invoice,
        on_delete=models.CASCADE,
        related_name="payments",       # invoice.payments.all() gives all payments for it
    )
    amount       = models.DecimalField(max_digits=10, decimal_places=2)
    method       = models.CharField(
        max_length=30,
        choices=PaymentMethod.choices,
    )
    status       = models.CharField(max_length=20, choices=PaymentStatus.choices, default=PaymentStatus.PENDING)
    provider_reference = models.CharField(max_length=100, blank=True, unique=True, null=True)
    provider_response = models.JSONField(blank=True, null=True)
    payment_date = models.DateTimeField(auto_now_add=True)
    # Who took the money at the desk (empty for online payments) and why.
    recorded_by = models.ForeignKey(
        "accounts.Staff", on_delete=models.SET_NULL, null=True, blank=True, related_name="recorded_payments",
    )
    note = models.CharField(max_length=255, blank=True, default="")

    class Meta:
        db_table = "payment"

    def __str__(self):
        return (
            f"Payment #{self.pk} — GH₵{self.amount} via {self.method} "
            f"(invoice {self.invoice_id})"
        )

    @property
    def is_refund(self):
        """Refunds are stored as negative payments, so balances add up on their own."""
        return self.amount < 0

    @property
    def receipt_number(self):
        prefix = "RF" if self.is_refund else "RC"
        return f"{prefix}-{self.hotel_id or 0:02d}-{self.pk:06d}"


class InvoiceLine(models.Model):
    """
    One item on a guest's bill (the folio): room nights, the booking fee, VAT,
    room service, an early-departure fee, a room-change adjustment...

    The invoice total is always the sum of its lines. Credits (unused nights,
    a downgrade) are lines with a negative amount, so nothing is ever deleted
    from a bill: the history of every charge stays visible.

    ``service_date`` is when the item was earned. For room nights it is the
    first night and ``nights`` says how many, so reports can count only the
    nights that fall inside a period (accrual accounting).
    """

    class Kind(models.TextChoices):
        ROOM          = "room",          "Room nights"
        SERVICE_FEE   = "service_fee",   "Booking service fee"
        TAX           = "tax",           "VAT"
        ROOM_SERVICE  = "room_service",  "Room service"
        EARLY_DEPARTURE_FEE = "early_departure_fee", "Early departure fee"
        ROOM_CHANGE   = "room_change",   "Room change"
        ADJUSTMENT    = "adjustment",    "Adjustment"

    invoice      = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="lines")
    kind         = models.CharField(max_length=30, choices=Kind.choices)
    description  = models.CharField(max_length=255)
    quantity     = models.DecimalField(max_digits=8, decimal_places=2, default=1)
    unit_price   = models.DecimalField(max_digits=10, decimal_places=2)
    amount       = models.DecimalField(max_digits=10, decimal_places=2)
    service_date = models.DateField()
    nights       = models.PositiveIntegerField(default=0, help_text="Room lines: how many nights from service_date.")
    created_at   = models.DateTimeField(auto_now_add=True)
    created_by   = models.ForeignKey(
        "accounts.Staff", on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )

    class Meta:
        db_table = "invoice_line"
        ordering = ("service_date", "pk")

    def __str__(self):
        return f"{self.description}: GH₵{self.amount}"


class Expense(models.Model):
    """
    Money the hotel spends: electricity, water, wages, supplies, repairs...

    Recorded on the accrual basis by ``expense_date`` (the period the cost
    belongs to), which is what the income statement uses. ``group`` puts each
    category in the right section of the statement.
    """

    class Category(models.TextChoices):
        ELECTRICITY   = "electricity",   "Electricity"
        WATER         = "water",         "Water"
        GAS_FUEL      = "gas_fuel",      "Gas & generator fuel"
        INTERNET      = "internet",      "Internet & phone"
        SALARIES      = "salaries",      "Salaries & wages"
        FOOD_BEVERAGE = "food_beverage", "Food & beverage supplies"
        HOUSEKEEPING  = "housekeeping",  "Laundry & housekeeping supplies"
        MAINTENANCE   = "maintenance",   "Repairs & maintenance"
        MARKETING     = "marketing",     "Marketing & commissions"
        INSURANCE     = "insurance",     "Insurance"
        RENT          = "rent",          "Rent & property rates"
        ADMIN         = "admin",         "Office & administration"
        BANK_FEES     = "bank_fees",     "Bank & payment fees"
        OTHER         = "other",         "Other"

    # Income-statement sections.
    COST_OF_SALES = {Category.FOOD_BEVERAGE, Category.HOUSEKEEPING}
    UTILITIES = {Category.ELECTRICITY, Category.WATER, Category.GAS_FUEL, Category.INTERNET}

    hotel        = models.ForeignKey("hotels.Hotel", on_delete=models.CASCADE, related_name="expenses")
    category     = models.CharField(max_length=30, choices=Category.choices)
    description  = models.CharField(max_length=255)
    vendor       = models.CharField(max_length=120, blank=True, default="", help_text="Who was paid, e.g. ECG, Ghana Water")
    amount       = models.DecimalField(max_digits=12, decimal_places=2)
    expense_date = models.DateField(help_text="The day or billing period the cost belongs to.")
    reference    = models.CharField(max_length=80, blank=True, default="", help_text="Bill, meter or receipt number")
    recorded_by  = models.ForeignKey(
        "accounts.Staff", on_delete=models.SET_NULL, null=True, blank=True, related_name="expenses_recorded",
    )
    created_at   = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "expense"
        ordering = ("-expense_date", "-pk")

    def __str__(self):
        return f"{self.get_category_display()} GH₵{self.amount} on {self.expense_date}"

    @property
    def group(self):
        if self.category in self.COST_OF_SALES:
            return "cost_of_sales"
        if self.category in self.UTILITIES:
            return "utilities"
        return "operating"
