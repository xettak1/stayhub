"""
Front-desk operations on reservations and their rooms.

Shared by the staff dashboard API (frontend.views) and the mobile API
(apps.mobile.views) so both enforce exactly the same rules.

Every function raises OperationError(message, status) on a rule
violation; callers turn that into a JSON error response.
"""

from django.db import transaction
from django.utils import timezone

from apps.rooms.availability import room_is_free
from apps.rooms.models import Room, sync_room_maintenance_status

from .models import Reservation, RoomReservation


S = Reservation.ReservationStatus
READY_HOUSEKEEPING = (Room.HousekeepingStatus.CLEAN, Room.HousekeepingStatus.INSPECTED)


class OperationError(Exception):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.message = message
        self.status = status


def reservation_rooms(reservation):
    return list(Room.objects.filter(room_reservations__resv=reservation).order_by("room_number"))


def assign_room(reservation, room):
    if room.hotel_id != reservation.hotel_id:
        raise OperationError("That room belongs to a different hotel than the reservation.", 400)
    if reservation.status not in (S.PENDING, S.CONFIRMED):
        raise OperationError(f"Rooms can only be assigned to pending or confirmed reservations (this one is {reservation.get_status_display()}).")
    if room.status == Room.RoomStatus.MAINTENANCE:
        raise OperationError(f"Room {room.room_number} is under maintenance.")
    with transaction.atomic():
        room = Room.objects.select_for_update().get(pk=room.pk)
        if RoomReservation.objects.filter(resv=reservation, room=room).exists():
            raise OperationError(f"Room {room.room_number} is already assigned to this reservation.")
        if not room_is_free(room, reservation.check_in, reservation.check_out, exclude_reservation=reservation):
            raise OperationError(f"Room {room.room_number} is already booked for these dates.")
        RoomReservation.objects.create(resv=reservation, room=room)
    return room


def check_in(reservation):
    if reservation.status == S.CHECKED_IN:
        raise OperationError("Guest is already checked in.")
    if reservation.status == S.PENDING:
        raise OperationError("This reservation is still pending payment. Record or complete the payment before checking in.")
    if reservation.status != S.CONFIRMED:
        raise OperationError(f"This reservation is {reservation.get_status_display()} and cannot be checked in.")
    if timezone.localdate(reservation.check_in) > timezone.localdate():
        raise OperationError(f"Check-in opens on {timezone.localdate(reservation.check_in):%b %d, %Y}.")

    with transaction.atomic():
        rooms = list(
            Room.objects.select_for_update()
            .filter(room_reservations__resv=reservation)
            .order_by("room_number")
        )
        if not rooms:
            raise OperationError("No room is assigned to this reservation.")
        for room in rooms:
            if room.status == Room.RoomStatus.MAINTENANCE:
                raise OperationError(f"Room {room.room_number} is under maintenance. Assign a different room.")
            if room.status == Room.RoomStatus.OCCUPIED and room.reservation_id not in (None, reservation.pk):
                raise OperationError(f"Room {room.room_number} is still occupied by another guest.")
            if room.housekeeping_status not in READY_HOUSEKEEPING:
                raise OperationError(f"Room {room.room_number} is not ready yet (housekeeping: {room.get_housekeeping_status_display()}).")

        reservation.status = S.CHECKED_IN
        reservation.actual_check_in = timezone.now()
        reservation.save(update_fields=["status", "actual_check_in"])
        for room in rooms:
            room.status = Room.RoomStatus.OCCUPIED
            room.reservation = reservation
            room.housekeeping_status = Room.HousekeepingStatus.OUT_OF_SERVICE
            room.save(update_fields=["status", "reservation", "housekeeping_status"])
    return rooms


def check_out(reservation):
    if reservation.status != S.CHECKED_IN:
        raise OperationError("Guest must be checked in before checking out.")
    invoice = getattr(reservation, "invoice", None)
    if invoice is not None and invoice.status != invoice.InvoiceStatus.VOID and invoice.balance_due > 0:
        raise OperationError(f"Invoice #{invoice.pk} still has GH₵{invoice.balance_due:,.2f} outstanding. Settle it before check-out.")

    with transaction.atomic():
        rooms = list(Room.objects.select_for_update().filter(room_reservations__resv=reservation))
        reservation.status = S.CHECKED_OUT
        reservation.actual_check_out = timezone.now()
        reservation.save(update_fields=["status", "actual_check_out"])
        for room in rooms:
            if room.reservation_id not in (None, reservation.pk):
                continue  # room has since been given to someone else
            room.status = Room.RoomStatus.AVAILABLE
            room.reservation = None
            room.housekeeping_status = Room.HousekeepingStatus.DIRTY
            room.save(update_fields=["status", "reservation", "housekeeping_status"])
            # Maintenance reported while the guest was in now takes effect.
            sync_room_maintenance_status(room.pk)
    return rooms


def cancel(reservation, no_show=False):
    """Cancel (or mark as no-show) a reservation that has not started."""
    if reservation.status not in (S.PENDING, S.CONFIRMED):
        raise OperationError(f"Only pending or confirmed reservations can be cancelled (this one is {reservation.get_status_display()}).")
    if no_show and timezone.localdate(reservation.check_in) > timezone.localdate():
        raise OperationError("A guest can only be marked as a no-show on or after the check-in date.")

    with transaction.atomic():
        reservation.status = S.NO_SHOW if no_show else S.CANCELLED
        reservation.save(update_fields=["status"])
        invoice = getattr(reservation, "invoice", None)
        if invoice is not None and invoice.status == invoice.InvoiceStatus.UNPAID:
            invoice.status = invoice.InvoiceStatus.VOID
            invoice.save(update_fields=["status"])
        Room.objects.filter(reservation=reservation).exclude(status=Room.RoomStatus.OCCUPIED).update(reservation=None)
    return reservation


def expire_unpaid_holds():
    """Cancel pending, unpaid reservations whose payment hold has lapsed."""
    from apps.billing.models import Invoice
    from apps.rooms.availability import hold_minutes

    cutoff = timezone.now() - timezone.timedelta(minutes=hold_minutes())
    stale = Reservation.objects.filter(status=S.PENDING, booking_date__lt=cutoff).exclude(
        invoice__status__in=[Invoice.InvoiceStatus.PARTIAL, Invoice.InvoiceStatus.PAID]
    )
    count = 0
    for reservation in stale:
        cancel(reservation)
        count += 1
    return count
