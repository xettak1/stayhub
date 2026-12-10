from django.db import models


class Notification(models.Model):
    """A message for one staff member or one guest, shown behind the bell icon."""

    class NotificationType(models.TextChoices):
        USER_CREATED = "user_created", "User Created"
        USER_DELETED = "user_deleted", "User Deleted"
        BOOKING_CREATED = "booking_created", "Booking Created"
        BOOKING_CANCELLED = "booking_cancelled", "Booking Cancelled"
        PAYMENT_RECEIVED = "payment_received", "Payment Received"
        LOGIN_SUCCESS = "login_success", "Login Success"
        LOGIN_FAILED = "login_failed", "Login Failed"
        PASSWORD_CHANGED = "password_changed", "Password Changed"
        GUEST_REQUEST = "guest_request", "Guest Request"
        REPAIR_TASK = "repair_task", "Repair Task"
        STAY_UPDATE = "stay_update", "Stay Update"

    # Exactly one of these receives it: a staff member or a guest.
    user = models.ForeignKey("accounts.Staff", on_delete=models.CASCADE, related_name="notifications",
                             null=True, blank=True)
    guest = models.ForeignKey("guests.Guest", on_delete=models.CASCADE, related_name="notifications",
                              null=True, blank=True)
    notification_type = models.CharField(max_length=30, choices=NotificationType.choices)
    message = models.TextField()
    link = models.CharField(max_length=300, blank=True)  # where tapping it goes
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "notification"
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["user", "is_read"]), models.Index(fields=["guest", "is_read"])]

    def __str__(self):
        who = self.user.username if self.user_id else (self.guest.guest_email if self.guest_id else "?")
        return f"{self.notification_type} - {who}"
