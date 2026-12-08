"""
Payment rules shared by the Paystack webhook and the browser verify callback.

Keeping them in one place guarantees both paths agree on when a booking is
confirmed, and that a late payment can never double-book a room.
"""

import logging
import secrets

from apps.reservations.models import Reservation

from .models import Invoice, Payment

logger = logging.getLogger(__name__)

PAYABLE_RESERVATION_STATUSES = (
    Reservation.ReservationStatus.PENDING,
    Reservation.ReservationStatus.CONFIRMED,
    Reservation.ReservationStatus.CHECKED_IN,
)


def new_payment_reference(invoice):
    """A fresh Paystack reference per checkout attempt.

    Paystack rejects a reference it has already seen, so a fixed
    ``inv-{invoice}-{reservation}`` made every retry fail. The random suffix
    keeps the invoice and reservation ids parseable at the front.
    """
    return f"inv-{invoice.id}-{invoice.reservation_id}-{secrets.token_hex(4)}"


def parse_payment_reference(reference):
    """Return (invoice_id, reservation_id) from a reference, or (None, None)."""
    parts = (reference or "").split("-")
    if len(parts) >= 3 and parts[0] == "inv" and parts[1].isdigit() and parts[2].isdigit():
        return int(parts[1]), int(parts[2])
    return None, None


def checkout_blocker(invoice):
    """Why this invoice cannot be paid right now, or None when it can."""
    from apps.rooms.availability import booked_room_ids

    reservation = invoice.reservation
    if invoice.status == Invoice.InvoiceStatus.VOID:
        return "This invoice was cancelled and can no longer be paid."
    if invoice.balance_due <= 0:
        return "This invoice is already fully paid."
    if reservation is None or reservation.status not in PAYABLE_RESERVATION_STATUSES:
        return "This booking was cancelled and can no longer be paid."
    if reservation.status == Reservation.ReservationStatus.PENDING:
        # The payment hold may have lapsed: only take money if the room is
        # still free for these dates.
        taken = booked_room_ids(reservation.check_in, reservation.check_out, exclude_reservation=reservation)
        room_ids = set(reservation.room_reservations.values_list("room_id", flat=True))
        if room_ids & taken:
            return "Sorry, this room was booked by someone else while payment was pending. Please choose another room."
    return None


def record_paystack_payment(invoice, reference, amount, provider_response):
    """Apply a successful Paystack charge to a row-locked invoice.

    Idempotent per reference. Confirms a Pending reservation once the invoice
    is fully paid, unless its room was taken by another booking meanwhile;
    then the reservation stays Pending and hotel managers are alerted to move
    the guest or refund them.
    Returns ``{"confirmed": bool, "conflict": bool}``.
    """
    from apps.rooms.availability import booked_room_ids

    _, first_delivery = Payment.objects.update_or_create(
        provider_reference=reference,
        defaults={
            "invoice": invoice,
            "hotel": invoice.hotel,
            "amount": amount,
            "method": Payment.PaymentMethod.PAYSTACK,
            "status": Payment.PaymentStatus.SUCCESS,
            "provider_response": provider_response,
        },
    )
    paid_total = invoice.amount_paid
    if invoice.status == Invoice.InvoiceStatus.VOID:
        pass  # a cancelled booking's invoice stays void; staff refund it
    elif paid_total >= invoice.total_amount:
        invoice.status = Invoice.InvoiceStatus.PAID
    elif paid_total > 0:
        invoice.status = Invoice.InvoiceStatus.PARTIAL
    invoice.save(update_fields=["status"])

    result = {"confirmed": False, "conflict": False}
    reservation = invoice.reservation
    if reservation is not None and reservation.status not in PAYABLE_RESERVATION_STATUSES:
        # Paid on a checkout page opened before the booking was cancelled.
        result["conflict"] = True
        logger.error("Payment %s received for %s reservation %s.", reference, reservation.status, reservation.pk)
        if first_delivery:
            _alert_managers(
                reservation,
                f"A payment of GH₵{amount} was received for reservation #{reservation.pk}, "
                f"which is {reservation.get_status_display()}. Refund the guest or rebook them.",
            )
        return result
    if (
        invoice.status != Invoice.InvoiceStatus.PAID
        or reservation is None
        or reservation.status != Reservation.ReservationStatus.PENDING
    ):
        return result

    taken = booked_room_ids(reservation.check_in, reservation.check_out, exclude_reservation=reservation)
    room_ids = set(reservation.room_reservations.values_list("room_id", flat=True))
    if room_ids & taken:
        result["conflict"] = True
        logger.error(
            "Reservation %s was paid after its room was booked by someone else; left Pending for staff.",
            reservation.pk,
        )
        if first_delivery:
            _alert_managers(
                reservation,
                f"Reservation #{reservation.pk} was paid (GH₵{invoice.total_amount}) but its room was "
                "booked by another guest after the payment hold expired. Assign a different room "
                "or refund the guest.",
            )
        return result

    reservation.status = Reservation.ReservationStatus.CONFIRMED
    reservation.save(update_fields=["status"])
    result["confirmed"] = True
    return result


def _alert_managers(reservation, message):
    from django.db.models import Q

    from apps.accounts.models import Staff
    from apps.notifications.models import Notification

    recipients = Staff.objects.filter(is_active=True).filter(
        Q(role="admin") | Q(is_superuser=True) | Q(role="manager", hotel_id=reservation.hotel_id)
    )
    Notification.objects.bulk_create([
        Notification(
            user=user,
            notification_type=Notification.NotificationType.PAYMENT_RECEIVED,
            message=message,
        )
        for user in recipients
    ])
