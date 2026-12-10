"""
A booking's life at the front desk:

    Pending ──paid──▶ Confirmed ──check_in──▶ Checked_In ──check_out──▶ Checked_Out
       │                  │
       └──cancel──────────┴──▶ Cancelled / No_Show

Used by the staff dashboard, the mobile app and the REST API alike, so each
enforces the same rules. Every function raises BookingError on a broken rule.
"""

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.billing.models import Invoice, InvoiceLine
from apps.reservations.models import Reservation, RoomReservation
from apps.rooms.models import Room, sync_room_maintenance_status

from . import availability
from .dates import Stay
from .errors import BookingError

S = Reservation.ReservationStatus
READY = (Room.HousekeepingStatus.CLEAN, Room.HousekeepingStatus.INSPECTED)
NOT_STARTED = (S.PENDING, S.CONFIRMED)


def assign_room(reservation, room):
    """Add a room to a booking that hasn't started, if it's free for its dates."""
    if room.hotel_id != reservation.hotel_id:
        raise BookingError("That room belongs to a different hotel than the reservation.", 400)
    if reservation.status not in NOT_STARTED:
        raise BookingError(
            "Rooms can only be assigned to pending or confirmed reservations "
            f"(this one is {reservation.get_status_display()})."
        )
    with transaction.atomic():
        room = Room.objects.select_for_update(of=("self",)).get(pk=room.pk)
        if room.status == Room.RoomStatus.MAINTENANCE:
            raise BookingError(f"Room {room.room_number} is under maintenance.")
        if RoomReservation.objects.filter(resv=reservation, room=room).exists():
            raise BookingError(f"Room {room.room_number} is already assigned to this reservation.")
        if not availability.is_free(room, Stay.of(reservation), exclude=reservation):
            raise BookingError(f"Room {room.room_number} is already booked for these dates.")
        RoomReservation.objects.create(resv=reservation, room=room)
    return room


def check_in(reservation):
    """Paid booking + arrival day + every room ready → guest is in."""
    if reservation.status == S.CHECKED_IN:
        raise BookingError("Guest is already checked in.")
    if reservation.status == S.PENDING:
        raise BookingError("This reservation is still pending payment. Record or complete the payment before checking in.")
    if reservation.status != S.CONFIRMED:
        raise BookingError(f"This reservation is {reservation.get_status_display()} and cannot be checked in.")
    arrival = Stay.of(reservation).arrival_date
    if arrival > timezone.localdate():
        raise BookingError(f"Check-in opens on {arrival:%b %d, %Y}.")

    with transaction.atomic():
        rooms = list(Room.objects.select_for_update(of=("self",)).filter(room_reservations__resv=reservation).order_by("room_number"))
        if not rooms:
            raise BookingError("No room is assigned to this reservation.")
        for room in rooms:
            _ensure_ready(room, reservation)
        reservation.status = S.CHECKED_IN
        reservation.actual_check_in = timezone.now()
        reservation.save(update_fields=["status", "actual_check_in"])
        for room in rooms:
            room.status = Room.RoomStatus.OCCUPIED
            room.reservation = reservation
            room.housekeeping_status = Room.HousekeepingStatus.OUT_OF_SERVICE
            room.save(update_fields=["status", "reservation", "housekeeping_status"])
    return rooms


def _ensure_ready(room, reservation):
    if room.status == Room.RoomStatus.MAINTENANCE:
        raise BookingError(f"Room {room.room_number} is under maintenance. Assign a different room.")
    if room.status == Room.RoomStatus.OCCUPIED and room.reservation_id not in (None, reservation.pk):
        raise BookingError(f"Room {room.room_number} is still occupied by another guest.")
    if room.housekeeping_status not in READY:
        raise BookingError(
            f"Room {room.room_number} is not ready yet (housekeeping: {room.get_housekeeping_status_display()})."
        )


def check_out(reservation):
    """Settled invoice → guest leaves; rooms become available and dirty."""
    if reservation.status != S.CHECKED_IN:
        raise BookingError("Guest must be checked in before checking out.")
    invoice = Invoice.objects.filter(reservation=reservation).first()
    if invoice is not None and invoice.status != Invoice.InvoiceStatus.VOID and invoice.balance_due > 0:
        raise BookingError(
            f"Invoice {invoice.number} still has GH₵{invoice.balance_due:,.2f} outstanding. Settle it before check-out."
        )

    with transaction.atomic():
        rooms = list(Room.objects.select_for_update(of=("self",)).filter(room_reservations__resv=reservation))
        reservation.status = S.CHECKED_OUT
        reservation.actual_check_out = timezone.now()
        reservation.save(update_fields=["status", "actual_check_out"])
        for room in rooms:
            if room.reservation_id not in (None, reservation.pk):
                continue  # already handed to another guest
            room.status = Room.RoomStatus.AVAILABLE
            room.reservation = None
            room.housekeeping_status = Room.HousekeepingStatus.DIRTY
            room.save(update_fields=["status", "reservation", "housekeeping_status"])
            # Maintenance reported during the stay takes effect now.
            sync_room_maintenance_status(room.pk)
    return rooms


def cancel(reservation, no_show=False, by="staff", keep=Decimal("0"), actor=None):
    """Cancel a booking that hasn't started, or mark a no-show from arrival day.

    ``by`` records who cancelled: "staff", "guest" or "system" (a lapsed unpaid hold).
    ``keep`` is what the hotel keeps of the bill (a late-cancellation charge); the
    rest of anything paid becomes a refund owed. A no-show keeps the whole bill.
    """
    if reservation.status not in NOT_STARTED:
        raise BookingError(
            f"Only pending or confirmed reservations can be cancelled (this one is {reservation.get_status_display()})."
        )
    if no_show and Stay.of(reservation).arrival_date > timezone.localdate():
        raise BookingError("A guest can only be marked as a no-show on or after the check-in date.")

    with transaction.atomic():
        reservation.status = S.NO_SHOW if no_show else S.CANCELLED
        fields = ["status"]
        if not no_show:
            reservation.cancelled_at, reservation.cancelled_by = timezone.now(), by
            fields += ["cancelled_at", "cancelled_by"]
        reservation.save(update_fields=fields)
        if not no_show:
            _close_bill(reservation, keep, actor)
        Room.objects.filter(reservation=reservation).exclude(status=Room.RoomStatus.OCCUPIED).update(reservation=None)
    return reservation


def _close_bill(reservation, keep, actor=None):
    """A cancelled booking's bill: void it, or cut it down to the late-cancellation charge."""
    from apps.billing import ledger

    invoice = Invoice.objects.filter(reservation=reservation).first()
    if invoice is None or invoice.status == Invoice.InvoiceStatus.VOID:
        return
    keep = ledger.money(keep or 0)
    if keep <= 0:
        invoice.status = Invoice.InvoiceStatus.VOID  # everything paid is owed back (ledger.credit_due)
        invoice.save(update_fields=["status"])
        return
    ledger.ensure_lines(invoice)
    cut = ledger.money(invoice.total_amount) - keep
    if cut > 0:
        ledger.add_line(invoice, InvoiceLine.Kind.ADJUSTMENT,
                        f"Booking cancelled · the hotel keeps GH₵{keep:,.2f} (late cancellation)",
                        -cut, service_date=timezone.localdate(), actor=actor)


# ── Cancellation policy ─────────────────────────────────────────

def free_cancellation_hours():
    return int(getattr(settings, "FREE_CANCELLATION_HOURS", 48))


@dataclass
class CancellationTerms:
    allowed: bool               # the guest may cancel online
    reason: str                 # why not, when not allowed
    free_until: object          # last moment to cancel free
    free: bool                  # cancelling now costs nothing
    charge: Decimal             # the late-cancellation charge (first night + VAT)
    paid: Decimal
    keep: Decimal               # what the hotel keeps: never more than was paid
    refund: Decimal
    sent_to_paystack: Decimal = Decimal("0")


def cancellation_terms(reservation, now=None):
    """What cancelling now would cost. Free until FREE_CANCELLATION_HOURS before
    check-in; after that the first night (plus VAT) is kept and the rest refunded."""
    from apps.billing import ledger

    from . import pricing

    now = now or timezone.now()
    invoice = Invoice.objects.filter(reservation=reservation).first()
    paid = ledger.amount_paid(invoice) if invoice else Decimal("0")
    free_until = reservation.check_in - timedelta(hours=free_cancellation_hours())
    rooms = Room.objects.select_related("room_type").filter(room_reservations__resv=reservation)
    night = sum((ledger.money(pricing.nightly_rate(room)) for room in rooms), Decimal("0"))
    charge = night + ledger.tax_on(night)
    if invoice is not None:
        charge = min(charge, ledger.money(invoice.total_amount))
    free = now < free_until
    keep = Decimal("0") if free else min(charge, paid)
    allowed, reason = True, ""
    if reservation.status not in NOT_STARTED:
        allowed, reason = False, f"This booking is {reservation.get_status_display().lower()} and can't be cancelled."
    elif now >= reservation.check_in:
        allowed, reason = False, ("Your check-in time has passed, so the booking can't be cancelled online. "
                                  "Please contact the hotel.")
    return CancellationTerms(allowed=allowed, reason=reason, free_until=free_until, free=free or paid <= 0,
                             charge=charge, paid=paid, keep=keep, refund=max(Decimal("0"), paid - keep))


def cancel_by_guest(reservation):
    """The guest cancels their own booking. Returns the CancellationTerms applied.

    Free until FREE_CANCELLATION_HOURS (48) before check-in, then the first night is
    kept. Anything paid through Paystack beyond that goes straight back through
    Paystack; the rest is left for accounts to refund. The hotel's receptionists,
    manager and accountant are told.
    """
    from django.urls import reverse

    from apps.billing import refunds
    from apps.notifications.alerts import notify_hotel

    terms = cancellation_terms(reservation)
    if not terms.allowed:
        raise BookingError(terms.reason)
    with transaction.atomic():
        reservation = Reservation.objects.select_for_update(of=("self",)).get(pk=reservation.pk)
        terms = cancellation_terms(reservation)
        if not terms.allowed:
            raise BookingError(terms.reason)
        cancel(reservation, by="guest", keep=terms.keep)
    invoice = Invoice.objects.filter(reservation=reservation).first()
    sent = refunds.auto_refund(invoice, f"Booking {reservation.reference} cancelled by the guest") if invoice and terms.refund else 0
    terms.sent_to_paystack = sent
    stay = Stay.of(reservation)
    rooms = ", ".join(Room.objects.filter(room_reservations__resv=reservation).values_list("room_number", flat=True))
    if terms.paid <= 0:
        money = " Nothing had been paid."
    elif not terms.refund:
        money = f" The hotel keeps the GH₵{terms.keep:,.2f} paid (late cancellation)."
    else:
        money = f" Kept GH₵{terms.keep:,.2f}; refund GH₵{terms.refund:,.2f}"
        if sent >= terms.refund:
            money += ", sent back through Paystack."
        elif sent:
            money += f". GH₵{sent:,.2f} went back through Paystack; accounts must refund the rest."
        else:
            money += ". Accounts must refund it."
    notify_hotel(
        reservation.hotel_id,
        f"{reservation.guest.guest_name} cancelled booking {reservation.reference} "
        f"({stay.arrival_date:%d %b} to {stay.departure_date:%d %b}{', room ' + rooms if rooms else ''}). "
        f"The room is free again.{money}",
        roles=("receptionist", "manager", "accountant") if terms.refund > sent else ("receptionist", "manager"),
        kind="booking_cancelled", link=reverse("reservation_detail", args=[reservation.pk]),
    )
    return terms


def unassign_room(link):
    """Remove a room from a booking (REST API); not while the guest is in it."""
    if link.resv.status == S.CHECKED_IN:
        raise BookingError("Check the guest out before removing their room.", 400)
    link.delete()


def expire_unpaid_holds():
    """Cancel Pending, unpaid bookings whose hold has lapsed. Returns how many."""
    stale = Reservation.objects.filter(status=S.PENDING, booking_date__lt=availability.hold_cutoff()).exclude(
        invoice__status__in=availability.SETTLING_INVOICE_STATUSES
    )
    count = 0
    for reservation in stale:
        cancel(reservation, by="system")
        count += 1
    return count
