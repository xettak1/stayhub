from django.db import models


class Reservation(models.Model):
    """
    A guest's booking at the hotel.

    check_in / check_out     : the PLANNED dates when booking
    actual_check_in / out    : the REAL dates recorded when it actually happens
    (they often differ — guest arrives early, leaves late, etc.)

    One reservation can cover multiple rooms — that many-to-many
    relationship is handled by the RoomReservation junction table below.
    """

    class ReservationStatus(models.TextChoices):
        PENDING     = "Pending",      "Pending"
        CONFIRMED   = "Confirmed",    "Confirmed"
        CHECKED_IN  = "Checked_In",   "Checked In"
        CHECKED_OUT = "Checked_Out",  "Checked Out"
        CANCELLED   = "Cancelled",    "Cancelled"
        NO_SHOW     = "No_Show",      "No Show"

    guest = models.ForeignKey(
        "guests.Guest",
        on_delete=models.CASCADE,       # guest deleted → their reservations deleted too
        related_name="reservations",
    )
    hotel = models.ForeignKey(
        "hotels.Hotel", on_delete=models.CASCADE, null=True, blank=True, related_name="reservations",
    )
    check_in         = models.DateTimeField()
    check_out        = models.DateTimeField()
    actual_check_in  = models.DateTimeField(null=True, blank=True)  # filled on arrival
    actual_check_out = models.DateTimeField(null=True, blank=True)  # filled on departure
    status           = models.CharField(
        max_length=20,
        choices=ReservationStatus.choices,
        default=ReservationStatus.PENDING,
    )
    booking_date     = models.DateTimeField(auto_now_add=True)  # when the booking was made
    # Filled when it is cancelled: who did it ("guest", "staff" or "system" for an
    # unpaid hold that lapsed), and when.
    cancelled_at     = models.DateTimeField(null=True, blank=True)
    cancelled_by     = models.CharField(max_length=10, blank=True, default="", db_default="")
    # What guests and staff quote: "SH-4K7Q-9MXT" (see new_reference). The
    # database id stays internal, so booking numbers can't be guessed or counted.
    reference        = models.CharField(max_length=12, unique=True, editable=False)

    class Meta:
        db_table = "reservation"

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = new_reference()
            update_fields = kwargs.get("update_fields")
            if update_fields is not None:
                kwargs["update_fields"] = set(update_fields) | {"reference"}
        super().save(*args, **kwargs)

    def __str__(self):
        return (
            f"Reservation {self.reference} — {self.guest.guest_name} "
            f"({self.check_in.date()} to {self.check_out.date()})"
        )


# Letters and digits that can't be mistaken for each other when read out or
# typed from a phone screen: no 0/O, 1/I/L, or U.
REFERENCE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"


def new_reference():
    """A fresh booking reference, e.g. SH-4K7Q-9MXT (30^8 ≈ 650 billion possibilities)."""
    import secrets

    while True:
        code = "".join(secrets.choice(REFERENCE_ALPHABET) for _ in range(8))
        reference = f"SH-{code[:4]}-{code[4:]}"
        if not Reservation.objects.filter(reference=reference).exists():
            return reference


def normalise_reference(text):
    """What a person typed ("sh 4k7q9mxt", "4K7Q-9MXT") as a stored reference, or ""."""
    code = "".join(ch for ch in (text or "").upper() if ch.isalnum())
    if code.startswith("SH"):
        code = code[2:]
    if len(code) != 8 or any(ch not in REFERENCE_ALPHABET for ch in code):
        return ""
    return f"SH-{code[:4]}-{code[4:]}"


class RoomReservation(models.Model):
    """
    Junction table linking Rooms to Reservations.

    WHY this table exists:
    A single reservation can cover more than one room
    (e.g. a family books rooms 101 and 102 under one reservation).
    A single room appears in many reservations over time.
    That is a many-to-many relationship — Django handles it with
    an explicit junction table like this one.

    unique_together prevents the same room being assigned to
    the same reservation twice by accident.
    """

    resv = models.ForeignKey(
        Reservation,
        on_delete=models.CASCADE,
        related_name="room_reservations",
    )
    room = models.ForeignKey(
        "rooms.Room",
        on_delete=models.CASCADE,
        related_name="room_reservations",
    )

    class Meta:
        db_table       = "room_reservation"
        unique_together = ("resv", "room")

    def __str__(self):
        return f"Resv #{self.resv_id} ↔ Room {self.room.room_number}"


class RoomMove(models.Model):
    """
    A guest moved from one room to another (before or during the stay).

    Hotel practice: when the *hotel* moves a guest (a fault, maintenance,
    overbooking) the guest never pays more, and a cheaper room is credited.
    When the *guest* asks to move, the difference in nightly rate is charged
    (or credited) for the nights still to come. ``rate_difference`` records
    the per-night change applied to the bill (0 when nothing changed).
    """

    class Reason(models.TextChoices):
        HOTEL = "hotel", "Hotel moved the guest (fault, repairs, overbooking)"
        GUEST = "guest", "Guest asked to move"

    resv       = models.ForeignKey(Reservation, on_delete=models.CASCADE, related_name="room_moves")
    from_room  = models.ForeignKey("rooms.Room", on_delete=models.SET_NULL, null=True, related_name="+")
    to_room    = models.ForeignKey("rooms.Room", on_delete=models.SET_NULL, null=True, related_name="+")
    reason     = models.CharField(max_length=10, choices=Reason.choices)
    note       = models.CharField(max_length=255, blank=True, default="")
    nights_affected = models.PositiveIntegerField(default=0)
    rate_difference = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    moved_by   = models.ForeignKey("accounts.Staff", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    moved_at   = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "room_move"
        ordering = ("-moved_at",)


class EarlyDeparture(models.Model):
    """
    A guest telling the hotel they will leave before their booked check-out.

    Standard handling: the front desk confirms the new departure date, the
    unused nights come off the bill, and an early-departure fee (one night's
    room rate by default, EARLY_DEPARTURE_FEE_NIGHTS) is charged unless the
    desk waives it (illness, emergencies, the hotel's own fault). Anything the
    guest already paid beyond the new total becomes a refund for accounts.
    """

    class Status(models.TextChoices):
        REQUESTED = "requested", "Waiting for the front desk"
        APPROVED  = "approved",  "Approved"
        DECLINED  = "declined",  "Declined"
        WITHDRAWN = "withdrawn", "Withdrawn by guest"
        RETAKEN   = "retaken",   "Guest stayed on after all"

    resv            = models.ForeignKey(Reservation, on_delete=models.CASCADE, related_name="early_departures")
    original_check_out = models.DateTimeField()
    new_departure   = models.DateField()
    reason          = models.CharField(max_length=255, blank=True, default="")
    status          = models.CharField(max_length=12, choices=Status.choices, default=Status.REQUESTED)
    unused_nights   = models.PositiveIntegerField(default=0)
    nights_credit   = models.DecimalField(max_digits=10, decimal_places=2, default=0, help_text="Room + VAT taken off the bill")
    fee_charged     = models.DecimalField(max_digits=10, decimal_places=2, default=0, help_text="Fee + VAT added to the bill")
    fee_waived      = models.BooleanField(default=False)
    staff_note      = models.CharField(max_length=255, blank=True, default="")
    handled_by      = models.ForeignKey("accounts.Staff", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    requested_at    = models.DateTimeField(auto_now_add=True)
    decided_at      = models.DateTimeField(null=True, blank=True)
    # Changing their mind: until ``retake_until`` (09:00 on the new departure
    # day) the room stays held and the guest can take the nights back.
    retake_until    = models.DateTimeField(null=True, blank=True)
    retaken_at      = models.DateTimeField(null=True, blank=True)
    retake_departure = models.DateField(null=True, blank=True)
    retake_nights   = models.PositiveIntegerField(db_default=0, default=0)
    retake_charge   = models.DecimalField(max_digits=10, decimal_places=2, db_default=0, default=0, help_text="Room + VAT added back")
    retake_reason   = models.CharField(max_length=255, blank=True, db_default="", default="")
    retake_fee_waived_by = models.ForeignKey("accounts.Staff", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")

    class Meta:
        db_table = "early_departure"
        ordering = ("-requested_at",)
