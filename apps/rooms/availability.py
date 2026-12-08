"""
Date-based room availability — the single source of truth for
"can this room be booked for these dates?".

A room's ``status`` field describes its *current physical* state
(AVAILABLE / OCCUPIED / MAINTENANCE). Whether it can be booked for a
future stay is decided only by overlapping reservations, so a booking
for March never blocks the room for tonight.

A reservation blocks a room when it is:
  * Confirmed (paid), or
  * Checked_In — until the guest actually checks out, even if they
    overstay the planned check-out date, or
  * Pending and either still inside the payment hold window
    (settings.BOOKING_HOLD_MINUTES) or already part-paid.
    Unpaid pending bookings older than the hold stop blocking, so an
    abandoned checkout never locks a room forever.
"""

from datetime import date, datetime, time, timedelta

from django.conf import settings
from django.db.models import Q
from django.utils import timezone


def hold_minutes():
    return int(getattr(settings, "BOOKING_HOLD_MINUTES", 30))


def parse_stay_datetime(raw):
    """Parse an ISO date or datetime from the client into an aware datetime.

    ``"2027-06-01"`` becomes midnight of that day in the current time zone;
    ``"2027-06-01T14:00:00Z"`` keeps its time. Returns None when invalid.
    """
    raw = (raw or "").strip() if isinstance(raw, str) else raw
    if not raw:
        return None
    if isinstance(raw, datetime):
        value = raw
    elif isinstance(raw, date):
        value = datetime.combine(raw, time.min)
    else:
        try:
            value = datetime.fromisoformat(raw)
        except ValueError:
            return None
    if timezone.is_naive(value):
        value = timezone.make_aware(value, timezone.get_current_timezone())
    return value


def blocking_reservation_q(prefix=""):
    """Q object matching reservations that hold their rooms."""
    from apps.billing.models import Invoice
    from apps.reservations.models import Reservation

    S = Reservation.ReservationStatus
    p = prefix
    cutoff = timezone.now() - timedelta(minutes=hold_minutes())
    return (
        Q(**{f"{p}status": S.CONFIRMED})
        | Q(**{f"{p}status": S.CHECKED_IN})
        | (
            Q(**{f"{p}status": S.PENDING})
            & (
                Q(**{f"{p}booking_date__gte": cutoff})
                | Q(**{f"{p}invoice__status__in": [Invoice.InvoiceStatus.PARTIAL, Invoice.InvoiceStatus.PAID]})
            )
        )
    )


def overlap_q(check_in, check_out, prefix=""):
    """Q for reservations whose stay overlaps [check_in, check_out).

    Back-to-back stays (one checks out the day the next checks in) do not
    overlap. A checked-in guest who has overstayed their planned check-out
    still occupies the room, so stays starting today are blocked until the
    front desk checks them out; later dates stay bookable.
    """
    from apps.reservations.models import Reservation

    p = prefix
    query = Q(**{f"{p}check_in__lt": check_out, f"{p}check_out__gt": check_in})
    now = timezone.now()
    end_of_today = timezone.make_aware(
        datetime.combine(timezone.localdate() + timedelta(days=1), time.min),
        timezone.get_current_timezone(),
    )
    if check_in < end_of_today:
        query |= Q(**{
            f"{p}status": Reservation.ReservationStatus.CHECKED_IN,
            f"{p}check_out__lte": now,
            f"{p}check_in__lt": check_out,
        })
    return query


def booked_room_ids(check_in, check_out, exclude_reservation=None):
    """IDs of rooms held by another reservation during the given stay."""
    from apps.reservations.models import RoomReservation

    links = RoomReservation.objects.filter(
        blocking_reservation_q("resv__") & overlap_q(check_in, check_out, "resv__")
    )
    if exclude_reservation is not None:
        links = links.exclude(resv_id=getattr(exclude_reservation, "pk", exclude_reservation))
    return set(links.values_list("room_id", flat=True))


def bookable_rooms(queryset, check_in, check_out, exclude_reservation=None):
    """Narrow a Room queryset to rooms bookable for the stay."""
    from .models import Room

    rooms = queryset.exclude(status=Room.RoomStatus.MAINTENANCE)
    if check_in and check_out:
        rooms = rooms.exclude(pk__in=booked_room_ids(check_in, check_out, exclude_reservation))
    return rooms


def room_is_free(room, check_in, check_out, exclude_reservation=None):
    from .models import Room

    if room.status == Room.RoomStatus.MAINTENANCE:
        return False
    return room.pk not in booked_room_ids(check_in, check_out, exclude_reservation)


def room_has_upcoming_bookings(room):
    """True when a blocking reservation for this room has not ended yet."""
    from apps.reservations.models import Reservation, RoomReservation

    now = timezone.now()
    return RoomReservation.objects.filter(room=room).filter(
        blocking_reservation_q("resv__")
        & (Q(resv__check_out__gt=now) | Q(resv__status=Reservation.ReservationStatus.CHECKED_IN))
    ).exists()


def nightly_rate(room):
    if room.price_per_night:
        return room.price_per_night
    if room.room_type:
        return room.room_type.price_per_night
    return 0
