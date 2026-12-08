"""
JSON endpoints used by the mobile app.

Authentication is the staff session (same as the web dashboards). Every
state-changing endpoint checks the caller's role and limits them to
their own hotel; only admins and superusers act across hotels. The
front-desk rules themselves live in apps.reservations.operations so the
mobile app and the web dashboard always behave identically.
"""

import json

from django.http import JsonResponse
from django.views.decorators.http import require_http_methods

from apps.notifications.models import Notification
from apps.reservations import operations as front_desk
from apps.reservations.models import Reservation
from apps.rooms.availability import bookable_rooms, nightly_rate, parse_stay_datetime
from apps.rooms.models import Room


FRONT_DESK_ROLES = ("receptionist", "manager", "admin")
HOUSEKEEPING_ROLES = ("housekeeping", "receptionist", "manager", "admin")


def _staff_scope(request, roles):
    """Return ((is_global, hotel_id), None) or (None, error_response)."""
    user = request.user
    if not user.is_authenticated:
        return None, JsonResponse({"detail": "Authentication required."}, status=401)
    if getattr(user, "is_superuser", False):
        return (True, user.hotel_id), None
    role = (getattr(user, "role", "") or "").lower()
    if role not in roles:
        return None, JsonResponse({"detail": "You do not have permission to do this."}, status=403)
    if role != "admin" and not user.hotel_id:
        return None, JsonResponse({"detail": "You are not assigned to a hotel."}, status=400)
    return (role == "admin", user.hotel_id), None


def _json_body(request):
    try:
        return json.loads(request.body or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None


@require_http_methods(["GET"])
def mobile_rooms(request):
    """Public list of bookable rooms; pass check_in/check_out to filter by dates."""
    check_in = parse_stay_datetime(request.GET.get("check_in"))
    check_out = parse_stay_datetime(request.GET.get("check_out"))
    rooms = Room.objects.select_related("hotel", "room_type")
    if request.GET.get("hotel", "").isdigit():
        rooms = rooms.filter(hotel_id=int(request.GET["hotel"]))
    rooms = bookable_rooms(rooms, check_in, check_out).order_by("hotel__hotel_name", "room_number")
    data = [
        {
            "id": room.id,
            "room_number": room.room_number,
            "floor": room.floor,
            "type": room.room_type.type_name if room.room_type else None,
            "price_per_night": str(nightly_rate(room)),
            "hotel": room.hotel.hotel_name,
        }
        for room in rooms
    ]
    return JsonResponse({"rooms": data})


def _scoped_reservation(request, payload, scope):
    is_global, hotel_id = scope
    reservation = Reservation.objects.select_related("guest", "hotel").filter(pk=payload.get("reservation_id")).first()
    if reservation is None:
        return None, JsonResponse({"detail": "Invalid reservation."}, status=404)
    if not is_global and reservation.hotel_id != hotel_id:
        return None, JsonResponse({"detail": "You can only manage reservations at your hotel."}, status=403)
    return reservation, None


@require_http_methods(["POST"])
def mobile_checkin(request):
    """Check a reservation in. An optional room_id assigns that room first."""
    scope, error = _staff_scope(request, FRONT_DESK_ROLES)
    if error:
        return error
    payload = _json_body(request)
    if payload is None:
        return JsonResponse({"detail": "Invalid JSON."}, status=400)
    reservation, error = _scoped_reservation(request, payload, scope)
    if error:
        return error

    try:
        room_id = payload.get("room_id")
        if room_id and not reservation.room_reservations.filter(room_id=room_id).exists():
            room = Room.objects.filter(pk=room_id, hotel_id=reservation.hotel_id).first()
            if room is None:
                return JsonResponse({"detail": "Invalid room for this reservation's hotel."}, status=404)
            front_desk.assign_room(reservation, room)
        rooms = front_desk.check_in(reservation)
    except front_desk.OperationError as exc:
        return JsonResponse({"detail": exc.message}, status=exc.status)

    return JsonResponse({
        "detail": "Checked in successfully.",
        "room": ", ".join(r.room_number for r in rooms),
        "guest": reservation.guest.guest_name,
    })


@require_http_methods(["POST"])
def mobile_checkout(request):
    scope, error = _staff_scope(request, FRONT_DESK_ROLES)
    if error:
        return error
    payload = _json_body(request)
    if payload is None:
        return JsonResponse({"detail": "Invalid JSON."}, status=400)
    reservation, error = _scoped_reservation(request, payload, scope)
    if error:
        return error
    try:
        front_desk.check_out(reservation)
    except front_desk.OperationError as exc:
        return JsonResponse({"detail": exc.message}, status=exc.status)
    return JsonResponse({"detail": "Checked out successfully."})


@require_http_methods(["POST"])
def mobile_housekeeping_update(request):
    """Set a room's housekeeping status (form-encoded room_id + status)."""
    scope, error = _staff_scope(request, HOUSEKEEPING_ROLES)
    if error:
        return error
    is_global, hotel_id = scope

    room = Room.objects.filter(pk=request.POST.get("room_id")).first()
    if room is None:
        return JsonResponse({"detail": "Room not found."}, status=404)
    if not is_global and room.hotel_id != hotel_id:
        return JsonResponse({"detail": "You can only update rooms at your hotel."}, status=403)

    status = (request.POST.get("status") or "").strip().upper()
    if status not in Room.HousekeepingStatus.values:
        return JsonResponse({"detail": "Invalid status."}, status=400)

    room.housekeeping_status = status
    room.save(update_fields=["housekeeping_status"])
    Notification.objects.create(
        user=request.user,
        notification_type=Notification.NotificationType.USER_CREATED,
        message=f"Room {room.room_number} housekeeping status updated to {status}",
    )
    return JsonResponse({"detail": "Status updated.", "status": status})
