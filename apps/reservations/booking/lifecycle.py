"""
A booking's life at the front desk:

    Pending ──paid──▶ Confirmed ──check_in──▶ Checked_In ──check_out──▶ Checked_Out
       │                  │
       └──cancel──────────┴──▶ Cancelled / No_Show

Used by the staff dashboard, the mobile app and the REST API alike, so each
enforces the same rules. Every function raises BookingError on a broken rule.
"""

from django.db import transaction
from django.utils import timezone

from apps.billing.models import Invoice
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
            f"Invoice #{invoice.pk} still has GH₵{invoice.balance_due:,.2f} outstanding. Settle it before check-out."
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


def cancel(reservation, no_show=False, by="staff"):
    """Cancel a booking that hasn't started, or mark a no-show from arrival day.

    ``by`` records who cancelled: "staff", "guest" or "system" (a lapsed unpaid hold).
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
        Invoice.objects.filter(reservation=reservation, status=Invoice.InvoiceStatus.UNPAID).update(
            status=Invoice.InvoiceStatus.VOID
        )
        Room.objects.filter(reservation=reservation).exclude(status=Room.RoomStatus.OCCUPIED).update(reservation=None)
    return reservation


def cancel_by_guest(reservation):
    """The guest cancels a booking they haven't paid for yet. Free: no money has changed hands.

    Paid bookings go through the front desk, which handles the refund. The hotel's
    receptionists and manager are told straight away.
    """
    from django.urls import reverse

    from apps.billing import ledger
    from apps.notifications.alerts import notify_hotel

    if reservation.status == S.CONFIRMED:
        raise BookingError("This booking is paid, so the hotel has to cancel it and arrange your refund. "
                           "Please call or message the front desk.")
    if reservation.status != S.PENDING:
        raise BookingError(f"This booking is {reservation.get_status_display().lower()} and can't be cancelled.")
    invoice = Invoice.objects.filter(reservation=reservation).first()
    if invoice is not None and ledger.amount_paid(invoice) > 0:
        raise BookingError("Part of this booking is already paid, so the front desk has to cancel it and "
                           "arrange your refund. Please contact the hotel.")
    with transaction.atomic():
        cancel(reservation, by="guest")
        stay = Stay.of(reservation)
        rooms = ", ".join(Room.objects.filter(room_reservations__resv=reservation).values_list("room_number", flat=True))
        notify_hotel(
            reservation.hotel_id,
            f"{reservation.guest.guest_name} cancelled booking #{reservation.pk} "
            f"({stay.arrival_date:%d %b} to {stay.departure_date:%d %b}{', room ' + rooms if rooms else ''}) "
            f"before paying. The room is free again.",
            kind="booking_cancelled", link=reverse("reservation_detail", args=[reservation.pk]),
        )
    return reservation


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
