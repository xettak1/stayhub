"""Placing a booking: guest + Pending reservation + room link + invoice, atomically."""

from dataclasses import dataclass

from django.db import transaction

from apps.billing import ledger
from apps.billing.models import Invoice
from apps.reservations.models import Reservation, RoomReservation
from apps.rooms.models import Room

from . import availability, pricing
from .dates import Stay
from .errors import BookingError
from .guests import GuestDetails, resolve_guest

FIELD_LABELS = (
    ("guest_name", "your full name"),
    ("guest_email", "your email address"),
    ("guest_phone", "your phone number"),
    ("nationality", "your nationality"),
    ("id_number", "your ID number"),
    ("room_id", "a room"),
    ("check_in", "a check-in date"),
    ("check_out", "a check-out date"),
)


def missing_fields_message(payload):
    """'Please add your phone number and your ID number.' or None when complete."""
    missing = [label for key, label in FIELD_LABELS if not str(payload.get(key) or "").strip()]
    if not missing:
        return None
    listed = missing[0] if len(missing) == 1 else ", ".join(missing[:-1]) + " and " + missing[-1]
    return f"Please add {listed}."


@dataclass
class BookingResult:
    reservation: Reservation
    invoice: Invoice
    created: bool  # False when the guest's own earlier, unpaid booking was reused


def place_booking(payload, actor=None):
    """Book one room for a guest from a client payload. Raises BookingError."""
    details = GuestDetails.from_payload(payload)
    room_id = payload.get("room_id")
    raw_in = (payload.get("check_in") or "").strip()
    raw_out = (payload.get("check_out") or "").strip()
    missing = missing_fields_message(payload)
    if missing:
        raise BookingError(missing, 400)

    stay = Stay.parse(raw_in, raw_out)
    room = Room.objects.select_related("hotel", "room_type").filter(pk=room_id).first()
    if room is None:
        raise BookingError("That room is no longer available. Please choose another one.", 404)
    if room.status == Room.RoomStatus.MAINTENANCE:
        raise BookingError("That room is closed for repairs. Please choose another one.")
    details.validate()

    with transaction.atomic():
        # Lock the room so two people booking it at the same moment are
        # served one after the other, and the second sees the first's hold.
        room = Room.objects.select_for_update(of=("self",)).select_related("hotel", "room_type").get(pk=room.pk)

        retry = _own_unpaid_booking(details.email, room, stay)
        if retry is not None and availability.is_free(room, stay, exclude=retry):
            return BookingResult(retry, retry.invoice, created=False)

        if not availability.is_free(room, stay):
            raise BookingError("Sorry, that room was just booked for these dates. Please choose another room or different dates.")

        guest = resolve_guest(details, actor)
        reservation = Reservation.objects.create(
            guest=guest,
            hotel=room.hotel,
            check_in=stay.check_in,
            check_out=stay.check_out,
            status=Reservation.ReservationStatus.PENDING,
        )
        # The room's own status is left alone: it describes the room now,
        # while this stay may be weeks away.
        RoomReservation.objects.create(resv=reservation, room=room)
        invoice = Invoice.objects.create(
            hotel=room.hotel,
            reservation=reservation,
            total_amount=pricing.quote(room, stay).total,
        )
        ledger.open_folio(invoice, [room], stay)  # itemised: nights, fee, VAT (same total)
    return BookingResult(reservation, invoice, created=True)


def _own_unpaid_booking(email, room, stay):
    """The same guest's Pending booking of this room for these exact dates.

    Pressing "Confirm & Pay" again (say, after closing the payment page) must
    reuse it rather than be blocked by it.
    """
    return (
        Reservation.objects.filter(
            guest__guest_email__iexact=email,
            status=Reservation.ReservationStatus.PENDING,
            check_in=stay.check_in,
            check_out=stay.check_out,
            room_reservations__room=room,
            invoice__isnull=False,
        )
        .select_related("invoice")
        .first()
    )
