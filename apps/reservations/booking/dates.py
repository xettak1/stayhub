"""A stay: the half-open period [check_in, check_out) a room is wanted for."""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from django.utils import timezone

from .errors import BookingError


def parse_moment(raw):
    """Turn an ISO date/datetime (or date/datetime object) into an aware datetime.

    A bare date means midnight local time. Returns None when it can't be read.
    """
    if isinstance(raw, str):
        raw = raw.strip()
    if not raw:
        return None
    if isinstance(raw, datetime):
        moment = raw
    elif isinstance(raw, date):
        moment = datetime.combine(raw, time.min)
    else:
        try:
            moment = datetime.fromisoformat(raw)
        except (TypeError, ValueError):
            return None
    if timezone.is_naive(moment):
        moment = timezone.make_aware(moment, timezone.get_current_timezone())
    return moment


def start_of_tomorrow():
    tomorrow = timezone.localdate() + timedelta(days=1)
    return timezone.make_aware(datetime.combine(tomorrow, time.min), timezone.get_current_timezone())


@dataclass(frozen=True)
class Stay:
    check_in: datetime
    check_out: datetime

    @classmethod
    def parse(cls, raw_check_in, raw_check_out, *, allow_past=False):
        """Read and validate a stay from client input; raises BookingError(400)."""
        check_in, check_out = parse_moment(raw_check_in), parse_moment(raw_check_out)
        if check_in is None or check_out is None:
            raise BookingError("check_in and check_out must be ISO 8601 dates or datetimes.", 400)
        stay = cls(check_in, check_out)
        if check_out <= check_in:
            raise BookingError("check_out must be after check_in.", 400)
        if not allow_past and stay.arrival_date < timezone.localdate():
            raise BookingError("Check-in cannot be in the past.", 400)
        return stay

    @classmethod
    def parse_optional(cls, raw_check_in, raw_check_out):
        """A stay when both ends are given and valid, else None (for searches)."""
        check_in, check_out = parse_moment(raw_check_in), parse_moment(raw_check_out)
        if check_in is None or check_out is None:
            return None
        if check_out <= check_in:
            raise BookingError("Check-out must be after check-in.", 400)
        return cls(check_in, check_out)

    @classmethod
    def of(cls, reservation):
        return cls(reservation.check_in, reservation.check_out)

    @property
    def arrival_date(self):
        return timezone.localdate(self.check_in)

    @property
    def departure_date(self):
        return timezone.localdate(self.check_out)

    @property
    def nights(self):
        """Nights charged: calendar days between arrival and departure, at least one."""
        return max(1, (self.departure_date - self.arrival_date).days)

    @property
    def starts_by_end_of_today(self):
        return self.check_in < start_of_tomorrow()
