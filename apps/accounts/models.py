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
