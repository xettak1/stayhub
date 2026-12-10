"""
Money in, bookings confirmed.

Every payment, whether a Paystack charge (webhook or browser callback) or
one recorded by staff at the desk, goes through ``apply_payment``, so all of
them follow one rule: a Pending booking becomes Confirmed when its invoice is
fully paid, unless its room was given to someone else in the meantime. Then
it stays Pending and managers are told to move or refund the guest.
"""

import logging
import secrets
from dataclasses import dataclass
from decimal import Decimal

from django.db import transaction
from django.db.models import Q

from apps.billing.models import Invoice, Payment
from apps.common.roles import staff_or_none as _staff
from apps.reservations.models import Reservation

from . import availability
from .errors import BookingError

logger = logging.getLogger(__name__)
S = Reservation.ReservationStatus
LIVE_STATUSES = (S.PENDING, S.CONFIRMED, S.CHECKED_IN)


# ── Paystack references ─────────────────────────────────────────

def new_reference(invoice):
    """A fresh reference per checkout attempt (Paystack rejects reused ones)."""
    return f"inv-{invoice.pk}-{invoice.reservation_id}-{secrets.token_hex(4)}"


def parse_reference(reference):
    """(invoice_id, reservation_id) from a reference, or (None, None)."""
    parts = (reference or "").split("-")
    if len(parts) >= 3 and parts[0] == "inv" and parts[1].isdigit() and parts[2].isdigit():
        return int(parts[1]), int(parts[2])
    return None, None


# ── Before taking money ─────────────────────────────────────────

def checkout_blocker(invoice):
    """Why ``invoice`` cannot be paid online right now, or None."""
    reservation = invoice.reservation
    if invoice.status == Invoice.InvoiceStatus.VOID:
        return "This invoice was cancelled and can no longer be paid."
    if invoice.balance_due <= 0:
        return "This invoice is already fully paid."
    if reservation is None or reservation.status not in LIVE_STATUSES:
        return "This booking was cancelled and can no longer be paid."
    if reservation.status == S.PENDING and availability.rooms_lost_by(reservation):
        return "Sorry, this room was booked by someone else while payment was pending. Please choose another room."
    return None


# ── Taking money ────────────────────────────────────────────────

@dataclass
class PaymentOutcome:
    invoice: Invoice
    confirmed: bool = False   # the booking became Confirmed
    conflict: bool = False    # paid, but the booking could not be honoured
    first_delivery: bool = True


def apply_payment(invoice_id, amount, method, reference=None, provider_response=None, recorded_by=None, note=""):
    """Record a successful payment and settle the booking. Idempotent per ``reference``.

    Returns None when the invoice does not exist.
    """
    amount = Decimal(amount)
    with transaction.atomic():
        # Locking the invoice serialises the webhook and the browser callback.
        invoice = Invoice.objects.select_for_update(of=("self",)).select_related("reservation").filter(pk=invoice_id).first()
        if invoice is None:
            return None
        fields = {
            "invoice": invoice,
            "hotel": invoice.hotel,
            "amount": amount,
            "method": method,
            "status": Payment.PaymentStatus.SUCCESS,
            "provider_response": provider_response,
            "recorded_by": recorded_by,
            "note": note[:255],
        }
        if reference:
            _, first = Payment.objects.update_or_create(provider_reference=reference, defaults=fields)
        else:
            Payment.objects.create(**fields)
            first = True
        outcome = PaymentOutcome(invoice=invoice, first_delivery=first)
        _refresh_invoice_status(invoice)
        _settle_booking(invoice, amount, outcome)
    return outcome


def record_desk_payment(invoice, amount, method, actor=None):
    """A payment taken by staff. Raises BookingError when it can't be accepted."""
    if method not in dict(Payment.PaymentMethod.choices):
        raise BookingError("Choose a valid payment method.", 400)
    if invoice.status == Invoice.InvoiceStatus.VOID:
        raise BookingError("Voided invoices cannot receive payments.")
    if invoice.status == Invoice.InvoiceStatus.PAID:
        raise BookingError(f"Invoice {invoice.number} is already fully paid.")
    balance = invoice.balance_due
    if amount > balance:
        raise BookingError(f"Amount exceeds the balance of GH₵{balance}.", 400)
    return apply_payment(invoice.pk, amount, method, recorded_by=_staff(actor))


def record_refund(invoice, amount, method, actor=None, note=""):
    """Pay a guest back what the hotel owes them (overpayment, unused nights, a cancelled stay).

    Stored as a negative payment so the invoice balance stays correct.
    """
    from apps.billing import ledger

    if method not in dict(Payment.PaymentMethod.choices):
        raise BookingError("Choose how the money was given back.", 400)
    try:
        amount = ledger.money(amount)
    except Exception:
        raise BookingError("Enter the amount refunded.", 400)
    owed = ledger.credit_due(invoice)
    if amount <= 0:
        raise BookingError("Enter the amount refunded.", 400)
    if amount > owed:
        raise BookingError(f"The guest is owed GH₵{owed:,.2f}; you can't refund more than that.", 400)
    if method == Payment.PaymentMethod.PAYSTACK:
        return _refund_through_paystack(invoice, amount, actor, note)
    with transaction.atomic():
        payment = Payment.objects.create(
            invoice=invoice, hotel=invoice.hotel, amount=-amount, method=method,
            status=Payment.PaymentStatus.SUCCESS, recorded_by=_staff(actor), note=(note or "Refund")[:255],
        )
        ledger.recompute(invoice)
        from django.urls import reverse

        from apps.notifications.alerts import notify_guest

        reservation = invoice.reservation
        notify_guest(reservation.guest if reservation else None,
                     f"The hotel refunded you GH₵{amount:,.2f} ({payment.get_method_display()}). Tap for the receipt.",
                     link=reverse("receipt", args=[payment.pk]))
    return payment


def _refund_through_paystack(invoice, amount, actor, note):
    """Send ``amount`` back to the card or wallet that paid. Returns the last refund Payment."""
    from apps.billing import refunds

    available = sum((left for _, left in refunds.refundable(invoice)), Decimal("0"))
    if available <= 0:
        raise BookingError("Nothing on this bill was paid through Paystack, so refund it another way.", 400)
    if amount > available:
        raise BookingError(f"Only GH₵{available:,.2f} was paid through Paystack; refund the rest another way.", 400)
    try:
        sent = refunds.auto_refund(invoice, note or "Refund", actor=actor, limit=amount, raise_errors=True)
    except refunds.RefundError as exc:
        raise BookingError(f"Paystack refused the refund: {exc}", 502)
    if sent <= 0:
        raise BookingError("Paystack did not take the refund. Try again or refund another way.", 502)
    return invoice.payments.filter(method=Payment.PaymentMethod.PAYSTACK, amount__lt=0).order_by("-pk").first()


def _refresh_invoice_status(invoice):
    if invoice.status == Invoice.InvoiceStatus.VOID:
        return  # a cancelled booking's invoice stays void; staff refund it
    paid = invoice.amount_paid
    if paid >= invoice.total_amount:
        invoice.status = Invoice.InvoiceStatus.PAID
    elif paid > 0:
        invoice.status = Invoice.InvoiceStatus.PARTIAL
    invoice.save(update_fields=["status"])


def _settle_booking(invoice, amount, outcome):
    reservation = invoice.reservation
    if reservation is None:
        return
    if reservation.status not in LIVE_STATUSES:
        # Paid on a checkout page opened before the booking was cancelled.
        outcome.conflict = True
        logger.error("Payment received for %s reservation %s.", reservation.status, reservation.pk)
        if outcome.first_delivery:
            alert_managers(
                reservation,
                f"A payment of GH₵{amount} was received for reservation {reservation.reference}, "
                f"which is {reservation.get_status_display()}. Refund the guest or rebook them.",
            )
        return
    if reservation.status != S.PENDING or invoice.status != Invoice.InvoiceStatus.PAID:
        return
    if availability.rooms_lost_by(reservation):
        outcome.conflict = True
        logger.error("Reservation %s was paid after its room went to another booking.", reservation.pk)
        if outcome.first_delivery:
            alert_managers(
                reservation,
                f"Reservation {reservation.reference} was paid (GH₵{invoice.total_amount}) but its room was "
                "booked by another guest after the payment hold expired. Assign a different room "
                "or refund the guest.",
            )
        return
    reservation.status = S.CONFIRMED
    reservation.save(update_fields=["status"])
    outcome.confirmed = True


def alert_managers(reservation, message):
    from apps.accounts.models import Staff
    from apps.notifications.models import Notification

    recipients = Staff.objects.filter(is_active=True).filter(
        Q(role="admin") | Q(is_superuser=True) | Q(role="manager", hotel_id=reservation.hotel_id)
    )
    Notification.objects.bulk_create([
        Notification(user=user, notification_type=Notification.NotificationType.PAYMENT_RECEIVED, message=message)
        for user in recipients
    ])
