"""Tell the right people that something needs them, or that something changed.

Everything here lands behind the bell icon (frontend /notifications/), with an
unread count on the bell until the person opens the list.
"""

from .models import Notification

T = Notification.NotificationType


def notify_hotel(hotel_id, message, roles=("receptionist", "manager"), kind=T.GUEST_REQUEST, link=""):
    """Every active staff member with one of ``roles`` at the hotel."""
    from apps.accounts.models import Staff

    recipients = Staff.objects.filter(is_active=True, hotel_id=hotel_id, role__in=roles)
    Notification.objects.bulk_create([
        Notification(user=user, notification_type=kind, message=message[:1000], link=link[:300])
        for user in recipients
    ])


def notify_staff(staff, message, link="", kind=T.GUEST_REQUEST):
    """One staff member."""
    return Notification.objects.create(user=staff, notification_type=kind, message=message[:1000], link=link[:300])


def notify_guest(guest, message, link="", kind=T.STAY_UPDATE):
    """One guest (apps.guests.Guest). Silently skipped when there is no guest."""
    if guest is None:
        return None
    return Notification.objects.create(guest=guest, notification_type=kind, message=message[:1000], link=link[:300])


def for_user(user):
    """The notifications that belong to the signed-in person, staff or guest."""
    from apps.common.roles import staff_or_none

    staff = staff_or_none(user)
    if staff is not None:
        return Notification.objects.filter(user=staff)
    guest_id = getattr(user, "pk", None) if getattr(user, "role", "") == "guest" else None
    if guest_id is None:
        return Notification.objects.none()
    return Notification.objects.filter(guest_id=guest_id)


def unread_count(user):
    return for_user(user).filter(is_read=False).count()
