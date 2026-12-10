"""
The guest's bill (folio): every charge and credit as a line on the invoice.

Rules, kept in one place:
  * The invoice total is always the sum of its lines. Nothing is deleted from
    a bill; a credit is a new line with a negative amount.
  * Taxable items get their own VAT line (pricing.TAX_RATE), so VAT collected
    can be reported separately: it is owed to the tax authority and is not
    the hotel's income.
  * After any change the invoice status is recomputed from what was paid.
    A bill that drops below what the guest already paid shows a credit
    (``credit_due``), which accounts pays back as a refund.
"""

from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from apps.common.roles import staff_or_none

from .models import Invoice, InvoiceLine, Payment

K = InvoiceLine.Kind
CENT = Decimal("0.01")


def money(value):
    return Decimal(value or 0).quantize(CENT, rounding=ROUND_HALF_UP)


def tax_on(amount):
    from apps.reservations.booking.pricing import TAX_RATE

    return money(Decimal(amount) * TAX_RATE)


# ── Reading a bill ──────────────────────────────────────────────

def amount_paid(invoice):
    """Money received minus refunds paid out."""
    return money(invoice.payments.filter(status=Payment.PaymentStatus.SUCCESS).aggregate(t=Sum("amount"))["t"])


def credit_due(invoice):
    """What the hotel owes the guest back (0 when nothing)."""
    if invoice.status == Invoice.InvoiceStatus.VOID:
        return amount_paid(invoice) if amount_paid(invoice) > 0 else Decimal("0")
    return max(Decimal("0"), amount_paid(invoice) - money(invoice.total_amount))


def recompute(invoice):
    """Total = sum of lines; status follows what was paid. Returns the invoice."""
    total = money(invoice.lines.aggregate(t=Sum("amount"))["t"])
    invoice.total_amount = total
    fields = ["total_amount"]
    if invoice.status != Invoice.InvoiceStatus.VOID:
        paid = amount_paid(invoice)
        if paid > 0 and paid >= total:
            invoice.status = Invoice.InvoiceStatus.PAID
        elif paid > 0:
            invoice.status = Invoice.InvoiceStatus.PARTIAL
        else:
            invoice.status = Invoice.InvoiceStatus.UNPAID
        fields.append("status")
    invoice.save(update_fields=fields)
    return invoice


# ── Writing a bill ──────────────────────────────────────────────

def add_line(invoice, kind, description, unit_price, *, quantity=1, service_date=None, nights=0,
             taxable=False, actor=None, refresh=True):
    """Add one charge (positive) or credit (negative), plus its VAT line when taxable."""
    unit_price = money(unit_price)
    quantity = Decimal(quantity)
    amount = money(unit_price * quantity)
    service_date = service_date or timezone.localdate()
    actor = staff_or_none(actor)
    with transaction.atomic():
        line = InvoiceLine.objects.create(
            invoice=invoice, kind=kind, description=description, quantity=quantity, unit_price=unit_price,
            amount=amount, service_date=service_date, nights=nights, created_by=actor,
        )
        if taxable and amount:
            tax = tax_on(amount)
            InvoiceLine.objects.create(
                invoice=invoice, kind=K.TAX, description=f"VAT on {description}", quantity=1, unit_price=tax,
                amount=tax, service_date=service_date, created_by=actor,
            )
        if refresh:
            recompute(invoice)
    return line


def open_folio(invoice, rooms, stay):
    """First lines of a new booking: room nights, booking fee, VAT (matches pricing.quote)."""
    from apps.reservations.booking import pricing

    arrival = stay.arrival_date
    subtotal = Decimal("0")
    for room in rooms:
        rate = money(pricing.nightly_rate(room))
        subtotal += rate * stay.nights
        add_line(invoice, K.ROOM, f"Room {room.room_number} · {stay.nights} night{'s' if stay.nights != 1 else ''}",
                 rate, quantity=stay.nights, service_date=arrival, nights=stay.nights, refresh=False)
    add_line(invoice, K.SERVICE_FEE, "Booking service fee", pricing.SERVICE_FEE, service_date=arrival, refresh=False)
    tax = money((subtotal + pricing.SERVICE_FEE) * pricing.TAX_RATE)
    add_line(invoice, K.TAX, "VAT (12%)", tax, service_date=arrival, refresh=False)
    return recompute(invoice)


def ensure_lines(invoice):
    """Give an invoice made before itemised bills existed its lines (idempotent)."""
    if invoice.lines.exists():
        return invoice
    from apps.reservations.booking import pricing
    from apps.reservations.booking.dates import Stay

    reservation = invoice.reservation
    stay = Stay.of(reservation)
    rooms = [link.room for link in reservation.room_reservations.select_related("room__room_type")]
    original = money(invoice.total_amount)
    with transaction.atomic():
        if rooms:
            open_folio(invoice, rooms, stay)
        # Keep the original total: whatever the lines don't explain stays as one adjustment.
        difference = original - money(invoice.lines.aggregate(t=Sum("amount"))["t"])
        if difference:
            add_line(invoice, K.ADJUSTMENT, "Balance carried from the original bill", difference,
                     service_date=stay.arrival_date, refresh=False)
        recompute(invoice)
    return invoice


# ── Stay changes ────────────────────────────────────────────────

def nights_between(start, end):
    return max(0, (end - start).days)


def first_night_from(stay, today=None):
    """The first night still to come (today if the guest is in-house)."""
    today = today or timezone.localdate()
    return max(stay.arrival_date, today)
