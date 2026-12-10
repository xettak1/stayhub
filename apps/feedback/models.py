from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models


class Feedback(models.Model):
    """
    A guest's review of their stay, tied to one specific reservation.

    Two ForeignKeys link it to both the Guest (who wrote it)
    and the Reservation (which stay it is about).

    unique_together on (guest, resv) means one guest can only
    leave one review per reservation — no duplicate submissions.

    rating uses Django validators to enforce the 1–6 range at the
    application level. The DB engineer's CHECK(1-6) constraint
    from the physical schema is replicated here as MinValueValidator
    and MaxValueValidator.
    """

    hotel = models.ForeignKey("hotels.Hotel", on_delete=models.CASCADE, null=True, blank=True, related_name="feedbacks")
    guest = models.ForeignKey(
        "guests.Guest",
        on_delete=models.CASCADE,
        related_name="feedbacks",
    )
    resv = models.ForeignKey(
        "reservations.Reservation",
        on_delete=models.CASCADE,
        related_name="feedbacks",
    )
    rating = models.SmallIntegerField(
        validators=[
            MinValueValidator(1),   # minimum rating: 1
            MaxValueValidator(5),   # matches the database schema CHECK(rating BETWEEN 1 AND 5)
        ]
    )
    comments = models.TextField(blank=True)
    date     = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table       = "feedback"
        unique_together = ("guest", "resv")  # one review per stay per guest

    def __str__(self):
        return (
            f"Feedback #{self.pk} — {self.guest.guest_name} "
            f"★{self.rating}/5 (Resv #{self.resv_id})"
        )


class Complaint(models.Model):
    """
    A problem a guest reports during their stay ("the AC is broken", "noise
    next door", "wrong charge on my bill").

    Unlike Feedback (a review after the stay), a complaint needs action now:
    the front desk and the manager see it at once, acknowledge it, reply to
    the guest and mark it resolved. Something broken in the room can be sent
    straight to maintenance, which opens a repair task for that room.
    """

    class Category(models.TextChoices):
        ROOM        = "room",        "Room condition"
        CLEANLINESS = "cleanliness", "Cleanliness"
        BROKEN      = "broken",      "Something is broken"
        NOISE       = "noise",       "Noise"
        STAFF       = "staff",       "Staff or service"
        BILLING     = "billing",     "Billing"
        OTHER       = "other",       "Other"

    class Status(models.TextChoices):
        OPEN        = "open",        "Received"
        IN_PROGRESS = "in_progress", "Being handled"
        RESOLVED    = "resolved",    "Resolved"

    hotel       = models.ForeignKey("hotels.Hotel", on_delete=models.CASCADE, related_name="complaints")
    guest       = models.ForeignKey("guests.Guest", on_delete=models.CASCADE, related_name="complaints")
    resv        = models.ForeignKey("reservations.Reservation", on_delete=models.CASCADE, related_name="complaints")
    room        = models.ForeignKey("rooms.Room", on_delete=models.SET_NULL, null=True, blank=True, related_name="complaints")
    category    = models.CharField(max_length=20, choices=Category.choices)
    description = models.TextField()
    urgent      = models.BooleanField(default=False)
    status      = models.CharField(max_length=20, choices=Status.choices, default=Status.OPEN)
    response    = models.TextField(blank=True, default="", help_text="Reply shown to the guest")
    handled_by  = models.ForeignKey("accounts.Staff", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    maintenance = models.ForeignKey("rooms.Maintenance", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at  = models.DateTimeField(auto_now_add=True)
    updated_at  = models.DateTimeField(auto_now=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "complaint"
        ordering = ("-created_at",)

    def __str__(self):
        return f"Complaint #{self.pk} — {self.get_category_display()} [{self.status}]"
