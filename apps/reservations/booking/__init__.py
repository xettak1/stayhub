"""
StayHub booking logic: one place for every rule about rooms, stays and payment.

    dates         Stay — the period a room is wanted for; parsing and nights
    availability  which rooms are free for a stay (holds, clashes, payment hold)
    pricing       what a stay costs (rate × nights + service fee + tax)
    guests        who the booking is for; who may change a guest's details
    place         placing a booking (guest + reservation + room + invoice)
    payments      taking money and confirming bookings (Paystack and desk)
    lifecycle     assign room, check in, check out, cancel, expire holds

Views, the mobile API and the REST API only translate HTTP to and from these
functions; each raises BookingError(message, status) when a rule is broken.
"""

from .errors import BookingError

__all__ = ["BookingError"]
