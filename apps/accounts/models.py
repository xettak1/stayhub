from django.contrib.auth.models import AbstractUser
from django.db import models
 
 
class Staff(AbstractUser):
    hotel = models.ForeignKey(
        "hotels.Hotel",
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="staff_members",
    )
    department = models.ForeignKey(
        "hotels.Department",
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="staff_members",
    )
    staff_name  = models.CharField(max_length=100)
    staff_phone = models.CharField(max_length=20, blank=True)
    role        = models.CharField(max_length=50)
    hired_at    = models.DateTimeField(auto_now_add=True)
    profile_picture = models.FileField(upload_to="profile_pictures/", blank=True, null=True)
    two_factor_enabled = models.BooleanField(default=False, help_text="Require a one-time code by email/SMS when signing in.")

    class Employment(models.TextChoices):
        ACTIVE    = "active",    "Active"
        SUSPENDED = "suspended", "Suspended"
        DISMISSED = "dismissed", "Dismissed"

    # HR (apps.accounts.hr): pay and employment status. Suspended or dismissed
    # staff can't sign in (is_active follows employment_status), but their
    # records stay so past payments, repairs and bookings still show who did them.
    monthly_salary    = models.DecimalField(max_digits=12, decimal_places=2, default=0, db_default=0)
    employment_status = models.CharField(max_length=10, choices=Employment.choices, default="active", db_default="active")
    status_reason     = models.CharField(max_length=255, blank=True, default="", db_default="")
    status_changed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "staff"

    def clean(self):
        super().clean()
        from django.core.exceptions import ValidationError

        from apps.common.roles import needs_hotel

        if needs_hotel(self.role) and self.hotel_id is None:
            raise ValidationError({"hotel": f"A {self.role} must be assigned to a hotel."})

    def save(self, *args, **kwargs):
        # The "admin" role and Django's superuser flag always go together, so
        # an admin created in Rooms & Staff gets full privileges (including the
        # /admin/ site) and a demoted admin loses them. A superuser made with
        # `createsuperuser` (no role yet) becomes an admin.
        role = (self.role or "").strip().lower()
        if self.is_superuser and not role:
            role = "admin"
        self.role = role
        is_admin = role == "admin"
        self.is_superuser = is_admin
        self.is_staff = is_admin
        update_fields = kwargs.get("update_fields")
        if update_fields is not None and "role" in update_fields:
            kwargs["update_fields"] = set(update_fields) | {"is_superuser", "is_staff"}
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.staff_name} ({self.role})"


class PayChange(models.Model):
    """Every change to a staff member's pay: a raise, a cut, or the starting salary."""

    staff = models.ForeignKey(Staff, on_delete=models.CASCADE, related_name="pay_changes")
    old_amount = models.DecimalField(max_digits=12, decimal_places=2)
    new_amount = models.DecimalField(max_digits=12, decimal_places=2)
    reason = models.CharField(max_length=255, blank=True)
    changed_by = models.ForeignKey(Staff, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "staff_pay_change"
        ordering = ["-created_at", "-pk"]

    @property
    def difference(self):
        return self.new_amount - self.old_amount
