"""What a stay costs. The booking pages show the same breakdown (booking.html,
walkin_booking.html), so keep their JavaScript in step with these numbers."""

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

SERVICE_FEE = Decimal("45.00")
TAX_RATE = Decimal("0.12")
CENT = Decimal("0.01")


def nightly_rate(room):
    """The room's own price, else its room type's, else 0."""
    if room.price_per_night:
        return room.price_per_night
    if room.room_type_id and room.room_type.price_per_night:
        return room.room_type.price_per_night
    return Decimal("0")


@dataclass(frozen=True)
class Quote:
    rate: Decimal
    nights: int
    service_fee: Decimal = SERVICE_FEE

    @property
    def subtotal(self):
        return self.rate * self.nights

    @property
    def tax(self):
        # Rounded half-up to the pesewa, exactly like the pages' JavaScript.
        return ((self.subtotal + self.service_fee) * TAX_RATE).quantize(CENT, rounding=ROUND_HALF_UP)

    @property
    def total(self):
        return (self.subtotal + self.service_fee + self.tax).quantize(CENT)


def quote(room, stay):
    return Quote(rate=Decimal(nightly_rate(room)), nights=stay.nights)
