"""
How a complaint works, from the guest's message to "resolved":

  1. A checked-in guest reports a problem (category, what's wrong, urgent or
     not). It is tied to their stay and room.
  2. The front desk and the manager of that hotel are notified at once and
     see it at the top of the Guest requests page.
  3. Staff acknowledge it ("Being handled") and write a reply the guest sees
     on their stay page. Something broken in the room can be sent to
     maintenance, which opens a repair task for housekeeping.
  4. Staff mark it resolved with a final reply. Resolved complaints stay on
     record so managers can see what went wrong and how fast it was fixed.
"""

from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from apps.common.roles import staff_or_none
from apps.notifications.alerts import notify_guest, notify_hotel
from apps.notifications.models import Notification
from apps.reservations.booking.errors import BookingError
from apps.reservations.models import Reservation
from apps.rooms.models import Maintenance

from .models import Complaint

C = Complaint.Status


def file_complaint(reservation, category, description, urgent=False):
    if reservation.status != Reservation.ReservationStatus.CHECKED_IN:
        raise BookingError("You can report a problem here while you are staying with us. "
                           "After your stay, please leave a review or contact the hotel.")
    if category not in Complaint.Category.values:
        raise BookingError("Choose what the problem is about.", 400)
    description = (description or "").strip()
    if len(description) < 5:
        raise BookingError("Tell us a little about the problem so we can fix it.", 400)
    link = reservation.room_reservations.select_related("room").first()
    complaint = Complaint.objects.create(
        hotel_id=reservation.hotel_id, guest=reservation.guest, resv=reservation, room=link.room if link else None,
        category=category, description=description[:2000], urgent=bool(urgent),
    )
    where = f"room {complaint.room.room_number}" if complaint.room else "a guest"
    notify_hotel(reservation.hotel_id, f"{'URGENT ' if urgent else ''}Complaint from {where} "
                                       f"({complaint.get_category_display()}): {description[:140]}")
    return complaint


def respond(complaint, status, response="", actor=None, send_to_maintenance=False):
    """Staff update: acknowledge, reply, send to maintenance, or resolve."""
    if status not in C.values:
        raise BookingError("Choose a valid status.", 400)
    if complaint.status == C.RESOLVED:
        raise BookingError("This complaint is already resolved.")
    response = (response or "").strip()
    if status == C.RESOLVED and not (response or complaint.response):
        raise BookingError("Write a short reply telling the guest how it was resolved.", 400)
    if send_to_maintenance and complaint.room is None:
        raise BookingError("This complaint isn't linked to a room.", 400)
    old_status, old_response = complaint.status, complaint.response
    opened_task = False
    with transaction.atomic():
        if send_to_maintenance:
            if complaint.maintenance_id is None:
                complaint.maintenance = Maintenance.objects.create(
                    room=complaint.room, hotel_id=complaint.hotel_id, staff=None,
                    issue=f"Guest complaint #{complaint.pk}: {complaint.description[:500]}",
                )
                opened_task = True
            if status == C.OPEN:
                status = C.IN_PROGRESS
        complaint.status = status
        if response:
            complaint.response = response[:2000]
        if staff_or_none(actor):
            complaint.handled_by = actor
        complaint.resolved_at = timezone.now() if status == C.RESOLVED else None
        complaint.save()

        if opened_task:
            notify_hotel(
                complaint.hotel_id,
                f"{'URGENT ' if complaint.urgent else ''}Repair needed in room {complaint.room.room_number} "
                f"(guest complaint, {complaint.get_category_display()}): {complaint.description[:140]}",
                roles=("housekeeping", "labourer", "manager"), kind=Notification.NotificationType.REPAIR_TASK,
                link=reverse("housekeeping_dashboard"),
            )
        _tell_guest(complaint, old_status, old_response, opened_task)
    return complaint


def _tell_guest(complaint, old_status, old_response, opened_task):
    """Let the guest know their complaint moved on: a reply, a repair, or resolved."""
    replied = complaint.response and complaint.response != old_response
    if not (replied or opened_task or complaint.status != old_status):
        return
    text = complaint.description.strip().rstrip(".!")
    text = text if len(text) <= 60 else text[:57].rstrip() + "…"
    about = f"your report “{text}”"
    if complaint.status == C.RESOLVED:
        headline = f"Resolved: {about}."
    elif opened_task:
        headline = f"A repair is booked for {about}."
    elif replied:
        headline = f"The hotel replied to {about}."
    else:
        headline = f"The hotel is looking into {about}."
    message = f"{headline} Hotel: “{complaint.response}”" if replied else headline
    notify_guest(complaint.guest, message, link=reverse("guest_stay") + "#complaints")


def repair_finished(task):
    """The repair a complaint was sent to is fixed: resolve the complaint and tell the guest.

    Returns the complaints that were resolved.
    """
    resolved = []
    for complaint in Complaint.objects.filter(maintenance=task).exclude(status=C.RESOLVED).select_related("guest"):
        old_status, old_response = complaint.status, complaint.response
        complaint.status = C.RESOLVED
        complaint.response = "The repair is done. Please let us know if anything is still not right."
        complaint.resolved_at = timezone.now()
        complaint.save(update_fields=["status", "response", "resolved_at", "updated_at"])
        _tell_guest(complaint, old_status, old_response, opened_task=False)
        resolved.append(complaint)
    return resolved
