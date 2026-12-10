"""
Is a room free for a stay?

A room's ``status`` only describes it right now (available, occupied, under
maintenance). Whether it can be booked for a stay is decided by the other
reservations on it that *hold* the room and *clash* with the stay.

A reservation holds its rooms while it is:
  * Confirmed, or
  * Checked in (even past its planned check-out, until the desk checks it out), or
  * Pending and either inside the payment hold (BOOKING_HOLD_MINUTES since it
    was made) or already partly/fully paid.
An abandoned, unpaid booking stops holding the room once its hold lapses.

A guest who left early keeps their room until EARLY_DEPARTURE_RETAKE_UNTIL
(09:00) on the new departure day, in case they change their mind
(booking.changes.retake): until then the nights they gave back are held too.

Two stays clash when they overlap; back-to-back stays (one leaves the day the
next arrives) do not. A checked-in guest who has overstayed clashes with any
stay starting today, but not with later ones.
"""

from datetime import timedelta

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from apps.billing.models import Invoice
from apps.reservations.models import EarlyDeparture, Reservation, RoomReservation
from apps.rooms.models import Room

S = Reservation.ReservationStatus
SETTLING_INVOICE_STATUSES = (Invoice.InvoiceStatus.PARTIAL, Invoice.InvoiceStatus.PAID)


def hold_minutes():
    return int(getattr(settings, "BOOKING_HOLD_MINUTES", 30))


def hold_cutoff():
    """Pending bookings made before this moment no longer hold their room unless paid."""
    return timezone.now() - timedelta(minutes=hold_minutes())


def holds_room(field=""):
    """Q for reservations that currently hold their rooms. ``field`` prefixes lookups."""
    f = field
    within_hold = Q(**{f"{f}booking_date__gte": hold_cutoff()})
    has_paid = Q(**{f"{f}invoice__status__in": SETTLING_INVOICE_STATUSES})
    return (
        Q(**{f"{f}status__in": (S.CONFIRMED, S.CHECKED_IN)})
        | (Q(**{f"{f}status": S.PENDING}) & (within_hold | has_paid))
    )


def clashes_with(stay, field=""):
    """Q for reservations whose time in the room clashes with ``stay``."""
    f = field
    clash = Q(**{f"{f}check_in__lt": stay.check_out, f"{f}check_out__gt": stay.check_in})
    if stay.starts_by_end_of_today:
        clash |= Q(**{
            f"{f}status": S.CHECKED_IN,
            f"{f}check_out__lte": timezone.now(),
            f"{f}check_in__lt": stay.check_out,
        })
    return clash


def taken_room_ids(stay, exclude=None):
    """IDs of rooms another reservation holds during ``stay``."""
    links = RoomReservation.objects.filter(holds_room("resv__") & clashes_with(stay, "resv__"))
    held = EarlyDeparture.objects.filter(
        status=EarlyDeparture.Status.APPROVED, retake_until__gt=timezone.now(), resv__status=S.CHECKED_IN,
        original_check_out__gt=stay.check_in, resv__check_out__lt=stay.check_out,
    )
    if exclude is not None:
        exclude_id = getattr(exclude, "pk", exclude)
        links = links.exclude(resv_id=exclude_id)
        held = held.exclude(resv_id=exclude_id)
    taken = set(links.values_list("room_id", flat=True))
    taken |= set(RoomReservation.objects.filter(resv_id__in=held.values("resv_id")).values_list("room_id", flat=True))
    return taken


def free_rooms(rooms, stay=None, exclude=None):
    """Narrow a Room queryset to rooms that can be booked (for ``stay``, when given)."""
    rooms = rooms.exclude(status=Room.RoomStatus.MAINTENANCE)
    if stay is not None:
        rooms = rooms.exclude(pk__in=taken_room_ids(stay, exclude))
    return rooms


def is_free(room, stay, exclude=None):
    return room.status != Room.RoomStatus.MAINTENANCE and room.pk not in taken_room_ids(stay, exclude)


def rooms_lost_by(reservation):
    """Rooms of ``reservation`` that another reservation now holds for its dates."""
    from .dates import Stay

    own = set(reservation.room_reservations.values_list("room_id", flat=True))
    return own & taken_room_ids(Stay.of(reservation), exclude=reservation)


def has_future_commitments(room):
    """True while a holding reservation on this room has not finished."""
    unfinished = Q(resv__check_out__gt=timezone.now()) | Q(resv__status=S.CHECKED_IN)
    return RoomReservation.objects.filter(room=room).filter(holds_room("resv__") & unfinished).exists()
