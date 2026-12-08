"""Who a booking is for, and when an existing guest's details may change."""

import re
from dataclasses import dataclass

from apps.guests.models import Guest

from .errors import BookingError

GHANA_CARD = re.compile(r"GHA-\d{9}-\d")
STAFF_WHO_EDIT_GUESTS = ("admin", "manager", "receptionist")


def ghana_card_valid(value):
    return bool(GHANA_CARD.fullmatch((value or "").strip().upper()))


@dataclass(frozen=True)
class GuestDetails:
    name: str
    email: str
    phone: str
    id_number: str
    nationality: str

    @classmethod
    def from_payload(cls, payload):
        details = cls(
            name=(payload.get("guest_name") or "").strip(),
            email=(payload.get("guest_email") or "").strip().lower(),
            phone=(payload.get("guest_phone") or "").strip(),
            id_number=(payload.get("id_number") or "").strip(),
            nationality=(payload.get("nationality") or "").strip(),
        )
        return details

    @property
    def complete(self):
        return all((self.name, self.email, self.phone, self.id_number, self.nationality))

    def validate(self):
        if self.nationality.lower() == "ghana" and not ghana_card_valid(self.id_number):
            raise BookingError("Ghana Card PIN must use the format GHA-123456789-0.", 400)
        # An ID document belongs to one person: refuse rather than hit the
        # unique constraint (a 500) when another guest already has it.
        if Guest.objects.filter(id_number=self.id_number).exclude(guest_email__iexact=self.email).exists():
            raise BookingError("This ID number is already registered to a different email address.", 409)


def may_edit_guest(actor, email):
    """The guest themself (signed in with that email) and front-desk staff may."""
    if actor is None or not actor.is_authenticated:
        return False
    if (actor.email or "").lower() == email:
        return True
    return (getattr(actor, "role", "") or "").lower() in STAFF_WHO_EDIT_GUESTS


def resolve_guest(details, actor):
    """Find or create the guest for ``details``.

    For an existing guest, anyone else typing their email can only fill in
    blank fields; it never overwrites what the guest already has.
    """
    guest, created = Guest.objects.get_or_create(
        guest_email=details.email,
        defaults={
            "guest_name": details.name,
            "guest_phone": details.phone,
            "id_number": details.id_number,
            "nationality": details.nationality,
        },
    )
    if created:
        return guest

    overwrite = may_edit_guest(actor, details.email)
    changed = []
    for field, value in (
        ("guest_name", details.name),
        ("guest_phone", details.phone),
        ("id_number", details.id_number),
        ("nationality", details.nationality),
    ):
        current = getattr(guest, field)
        if current != value and (overwrite or not current):
            setattr(guest, field, value)
            changed.append(field)
    if changed:
        guest.save(update_fields=changed)
    return guest
