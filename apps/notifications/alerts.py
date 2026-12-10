"""Tell the right staff at a hotel that something needs them."""

from .models import Notification


def notify_hotel(hotel_id, message, roles=("receptionist", "manager"), kind=Notification.NotificationType.GUEST_REQUEST):
    from apps.accounts.models import Staff

    recipients = Staff.objects.filter(is_active=True, hotel_id=hotel_id, role__in=roles)
    Notification.objects.bulk_create([
        Notification(user=user, notification_type=kind, message=message[:1000]) for user in recipients
    ])
