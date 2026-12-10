"""Keep open pages up to date without the user refreshing.

Vercel runs Django as short-lived functions, so the server cannot hold a
connection open to push updates. Instead every open page asks
GET /api/live/ every few seconds (only while the tab is visible) and gets:

  unread     the bell count
  notes      notifications newer than the last one the page saw (shown as pop-ups)
  sig        a fingerprint of the data this person can see; when it changes,
             pages that show live data reload themselves (when the user is idle)

The fingerprint only covers what the person's role works with (apps.common.roles),
so an accountant's page doesn't reload because a room was cleaned.
"""

import hashlib
from datetime import timedelta

from django.db.models import Count, Max, Q, Sum
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from apps.billing.models import Expense, Invoice, Payment
from apps.common import roles
from apps.common.mixins import is_global_user
from apps.feedback.models import Complaint
from apps.guests.models import Guest
from apps.notifications.alerts import for_user
from apps.reservations.models import EarlyDeparture, Reservation, RoomReservation
from apps.rooms.models import Maintenance, Room
from apps.services.models import ServiceRequest

MAX_NOTES = 5


@require_http_methods(["GET"])
def live(request):
    if not request.user.is_authenticated:
        return JsonResponse({"detail": "Signed out."}, status=401)
    mine = for_user(request.user)
    latest_id = mine.aggregate(m=Max("pk"))["m"] or 0
    try:
        since = int(request.GET.get("since", ""))
    except ValueError:
        since = None
    notes = []
    if since is not None and latest_id > since:
        notes = [
            {"id": n.pk, "message": n.message, "link": n.link, "type": n.notification_type}
            for n in mine.filter(pk__gt=since, is_read=False).order_by("-pk")[:MAX_NOTES]
        ]
    return JsonResponse({
        "unread": mine.filter(is_read=False).count(),
        "latest_id": latest_id,
        "notes": notes,
        "sig": signature(request.user),
    })


def signature(user):
    staff = roles.staff_or_none(user)
    parts = _staff_parts(staff) if staff is not None else _guest_parts(user)
    return hashlib.md5(repr(parts).encode()).hexdigest()[:16]


# ── Guests: everything about their own bookings and stay ─────────────

def _guest_parts(user):
    guest = Guest.objects.filter(guest_email__iexact=getattr(user, "email", "") or "").first()
    if guest is None:
        return ()
    return (
        list(Reservation.objects.filter(guest=guest).order_by("-pk")
             .values_list("pk", "status", "check_in", "check_out")[:50]),
        list(RoomReservation.objects.filter(resv__guest=guest).order_by("-pk").values_list("resv_id", "room_id")[:50]),
        list(ServiceRequest.objects.filter(resv__guest=guest).order_by("-pk").values_list("pk", "status")[:50]),
        list(Complaint.objects.filter(guest=guest).order_by("-pk")
             .values_list("pk", "status", "response", "maintenance_id")[:30]),
        list(EarlyDeparture.objects.filter(resv__guest=guest).order_by("-pk").values_list("pk", "status")[:20]),
        list(Invoice.objects.filter(reservation__guest=guest).order_by("-pk")
             .values_list("pk", "status", "total_amount")[:50]),
        Payment.objects.filter(invoice__reservation__guest=guest).aggregate(n=Count("pk"), m=Max("pk")),
    )


# ── Staff: what their role works with, at their hotel ────────────────

def _staff_parts(user):
    everywhere = is_global_user(user)
    hotel_id = getattr(user, "hotel_id", None)

    def at_hotel(qs, field="hotel_id"):
        return qs if everywhere else qs.filter(**{field: hotel_id})

    now = timezone.now()
    recent = now - timedelta(days=1)
    parts = []
    if roles.can(user, roles.VIEW_RESERVATIONS, roles.FRONT_DESK):
        active = at_hotel(Reservation.objects.filter(Q(check_out__gte=now - timedelta(days=2)) | Q(booking_date__gte=recent)))
        parts.append(list(active.order_by("pk").values_list("pk", "status", "check_in", "check_out")))
        parts.append(list(RoomReservation.objects.filter(resv__in=active).order_by("pk").values_list("resv_id", "room_id")))
    if roles.can(user, roles.VIEW_ROOMS, roles.HOUSEKEEPING_STATUS):
        parts.append(list(at_hotel(Room.objects.all()).order_by("pk")
                          .values_list("pk", "status", "housekeeping_status", "reservation_id")))
    if roles.can(user, roles.MAINTENANCE):
        parts.append(list(at_hotel(Maintenance.objects.filter(
            Q(status__in=Maintenance.ACTIVE_STATUSES) | Q(report_date__gte=recent.date())), "room__hotel_id")
            .order_by("pk").values_list("pk", "status", "staff_id", "assigned_to_id")))
    if roles.can(user, roles.GUEST_CARE):
        parts.append(list(at_hotel(Complaint.objects.filter(
            ~Q(status=Complaint.Status.RESOLVED) | Q(resolved_at__gte=recent)))
            .order_by("pk").values_list("pk", "status", "response", "maintenance_id")))
        parts.append(list(at_hotel(ServiceRequest.objects.filter(request_time__gte=recent), "resv__hotel_id")
                          .order_by("pk").values_list("pk", "status")))
        parts.append(list(at_hotel(EarlyDeparture.objects.filter(
            Q(status=EarlyDeparture.Status.REQUESTED) | Q(decided_at__gte=recent)), "resv__hotel_id")
            .order_by("pk").values_list("pk", "status")))
    if roles.can(user, roles.VIEW_FINANCE, roles.BILLING):
        parts.append(at_hotel(Invoice.objects.all()).aggregate(
            n=Count("pk"), m=Max("pk"), total=Sum("total_amount"),
            paid=Count("pk", filter=Q(status=Invoice.InvoiceStatus.PAID)),
            void=Count("pk", filter=Q(status=Invoice.InvoiceStatus.VOID)),
        ))
        parts.append(at_hotel(Payment.objects.all()).aggregate(n=Count("pk"), m=Max("pk"), s=Sum("amount")))
    if roles.can(user, roles.EXPENSES):
        parts.append(at_hotel(Expense.objects.all()).aggregate(n=Count("pk"), m=Max("pk"), s=Sum("amount")))
    return parts
