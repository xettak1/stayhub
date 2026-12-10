"""
What each staff role sees on its dashboard, and nothing else.

    admin         the whole company: every hotel side by side, system alerts
    manager       one hotel: occupancy, money, team, maintenance sign-off, feedback
    receptionist  today's front desk: arrivals, in-house guests, departures, holds
    accountant    money: collected, outstanding invoices, payments, methods
    housekeeping  rooms to clean / inspect, departures turning rooms over, repairs

Each function takes the request and returns the template context. Querysets
are limited to the user's hotel unless they are an admin.
"""

from datetime import timedelta
from decimal import Decimal

from django.db.models import Avg, Count, Q, Sum
from django.utils import timezone

from apps.accounts.models import Staff
from apps.billing.models import Invoice, Payment
from apps.common import roles
from apps.common.mixins import is_global_user
from apps.feedback.models import Feedback
from apps.hotels.models import Hotel
from apps.notifications.models import Notification
from apps.reservations.booking.availability import hold_cutoff
from apps.reservations.models import Reservation
from apps.rooms.models import Maintenance, Room

S = Reservation.ReservationStatus
OPEN_INVOICE = (Invoice.InvoiceStatus.UNPAID, Invoice.InvoiceStatus.PARTIAL)
OPEN_TASK = Maintenance.ACTIVE_STATUSES


def scoped(queryset, user, field="hotel_id"):
    if is_global_user(user):
        return queryset
    if not user.hotel_id:
        return queryset.none()
    return queryset.filter(**{field: user.hotel_id})


def _today_bounds():
    today = timezone.localdate()
    return today, today.replace(day=1)


def _money(value):
    return value if value is not None else Decimal("0")


def collected(payments, since):
    return _money(payments.filter(status=Payment.PaymentStatus.SUCCESS, payment_date__date__gte=since)
                  .aggregate(total=Sum("amount"))["total"])


def outstanding(invoices):
    """Total still owed on open invoices."""
    open_invoices = invoices.filter(status__in=OPEN_INVOICE)
    billed = _money(open_invoices.aggregate(total=Sum("total_amount"))["total"])
    paid = _money(Payment.objects.filter(invoice__in=open_invoices, status=Payment.PaymentStatus.SUCCESS)
                  .aggregate(total=Sum("amount"))["total"])
    return billed - paid


def occupancy(rooms):
    """(occupied, sellable, percent) — rooms under maintenance aren't sellable."""
    sellable = rooms.exclude(status=Room.RoomStatus.MAINTENANCE).count()
    occupied = rooms.filter(status=Room.RoomStatus.OCCUPIED).count()
    return occupied, sellable, round(100 * occupied / sellable) if sellable else 0


def room_board(rooms):
    return {
        "ready": rooms.filter(status=Room.RoomStatus.AVAILABLE,
                              housekeeping_status__in=(Room.HousekeepingStatus.CLEAN, Room.HousekeepingStatus.INSPECTED)).count(),
        "dirty": rooms.filter(status=Room.RoomStatus.AVAILABLE, housekeeping_status=Room.HousekeepingStatus.DIRTY).count(),
        "occupied": rooms.filter(status=Room.RoomStatus.OCCUPIED).count(),
        "maintenance": rooms.filter(status=Room.RoomStatus.MAINTENANCE).count(),
    }


def unread_alerts(user, limit=5):
    return Notification.objects.filter(user=user, is_read=False).order_by("-created_at")[:limit]


def _arrivals(reservations, today):
    return (reservations.filter(check_in__date=today, status__in=(S.PENDING, S.CONFIRMED))
            .select_related("guest").prefetch_related("room_reservations__room").order_by("check_in"))


def _departures(reservations, today):
    return (reservations.filter(status=S.CHECKED_IN, check_out__date__lte=today)
            .select_related("guest").prefetch_related("room_reservations__room").order_by("check_out"))


# ── Admin ───────────────────────────────────────────────────────

def admin_context(request):
    user = request.user
    today, month_start = _today_bounds()
    hotels = (
        Hotel.objects.annotate(
            room_total=Count("rooms", distinct=True),
            rooms_occupied=Count("rooms", filter=Q(rooms__status=Room.RoomStatus.OCCUPIED), distinct=True),
            staff_total=Count("staff_members", distinct=True),
            open_tasks=Count("maintenance_records", filter=Q(maintenance_records__status__in=OPEN_TASK), distinct=True),
            arrivals_today=Count("reservations", filter=Q(reservations__check_in__date=today,
                                                           reservations__status__in=(S.PENDING, S.CONFIRMED)), distinct=True),
        )
        .order_by("hotel_name")
    )
    revenue_by_hotel = dict(
        Payment.objects.filter(status=Payment.PaymentStatus.SUCCESS, payment_date__date__gte=month_start)
        .values_list("hotel_id").annotate(total=Sum("amount")).values_list("hotel_id", "total")
    )
    hotel_rows = []
    for hotel in hotels:
        sellable = hotel.room_total
        hotel_rows.append({
            "hotel": hotel,
            "occupancy": round(100 * hotel.rooms_occupied / sellable) if sellable else 0,
            "revenue": _money(revenue_by_hotel.get(hotel.pk)),
        })
    rooms = Room.objects.all()
    occupied, sellable, percent = occupancy(rooms)
    role_counts = dict(Staff.objects.filter(is_active=True).values_list("role").annotate(n=Count("pk")).values_list("role", "n"))
    return {
        "active": "dashboard",
        "hotel_rows": hotel_rows,
        "hotel_count": len(hotel_rows),
        "room_count": rooms.count(),
        "occupancy_percent": percent,
        "occupied_rooms": occupied,
        "sellable_rooms": sellable,
        "revenue_month": collected(Payment.objects.all(), month_start),
        "outstanding_total": outstanding(Invoice.objects.all()),
        "staff_by_role": [(role.title(), role_counts.get(role, 0)) for role in roles.STAFF_ROLES],
        "staff_without_hotel": [s for s in Staff.objects.filter(is_active=True, hotel__isnull=True) if roles.needs_hotel(s.role)],
        "alerts": unread_alerts(user),
        "stale_holds": Reservation.objects.filter(status=S.PENDING, booking_date__lt=hold_cutoff())
                       .exclude(invoice__status__in=(Invoice.InvoiceStatus.PARTIAL, Invoice.InvoiceStatus.PAID)).count(),
    }


# ── Manager ─────────────────────────────────────────────────────

def manager_context(request):
    user = request.user
    today, month_start = _today_bounds()
    rooms = scoped(Room.objects.all(), user)
    reservations = scoped(Reservation.objects.all(), user)
    invoices = scoped(Invoice.objects.all(), user)
    payments = scoped(Payment.objects.all(), user)
    team = scoped(Staff.objects.filter(is_active=True), user)
    feedback = scoped(Feedback.objects.select_related("guest"), user)
    tasks = scoped(Maintenance.objects.select_related("room", "staff"), user, "room__hotel_id")
    occupied, sellable, percent = occupancy(rooms)
    role_counts = dict(team.values_list("role").annotate(n=Count("pk")).values_list("role", "n"))
    return {
        "active": "dashboard",
        "hotel": user.hotel,
        "occupancy_percent": percent,
        "occupied_rooms": occupied,
        "sellable_rooms": sellable,
        "board": room_board(rooms),
        "arrivals": _arrivals(reservations, today)[:8],
        "departures": _departures(reservations, today)[:8],
        "arrivals_count": _arrivals(reservations, today).count(),
        "departures_count": _departures(reservations, today).count(),
        "revenue_month": collected(payments, month_start),
        "revenue_today": collected(payments, today),
        "outstanding_total": outstanding(invoices),
        "upcoming_week": reservations.filter(check_in__date__gt=today, check_in__date__lte=today + timedelta(days=7),
                                             status__in=(S.PENDING, S.CONFIRMED)).count(),
        "team_by_role": [(role.title(), role_counts.get(role, 0)) for role in roles.STAFF_ROLES if role != roles.ADMIN],
        "team_total": team.count(),
        "open_tasks": tasks.filter(status__in=OPEN_TASK).order_by("report_date")[:6],
        "resolved_tasks": tasks.filter(status=Maintenance.MaintenanceStatus.RESOLVED).order_by("-resolve_date")[:6],
        "rating_avg": feedback.aggregate(avg=Avg("rating"))["avg"],
        "rating_count": feedback.count(),
        "recent_feedback": feedback.order_by("-date")[:4],
        "alerts": unread_alerts(user),
        "guest_requests": _guest_requests(user),
    }


def _guest_requests(user):
    from .stay_views import guest_request_counts

    return guest_request_counts(user) if roles.can(user, roles.GUEST_CARE) else None


# ── Receptionist ────────────────────────────────────────────────

def receptionist_context(request):
    user = request.user
    today, _ = _today_bounds()
    now = timezone.now()
    reservations = scoped(Reservation.objects.all(), user)
    rooms = scoped(Room.objects.all(), user)
    in_house = (reservations.filter(status=S.CHECKED_IN).select_related("guest")
                .prefetch_related("room_reservations__room").order_by("check_out"))
    arrivals = list(_arrivals(reservations, today))
    for resv in arrivals:
        resv.desk_rooms = [link.room for link in resv.room_reservations.all()]
        resv.rooms_ready = bool(resv.desk_rooms) and all(
            r.housekeeping_status in (Room.HousekeepingStatus.CLEAN, Room.HousekeepingStatus.INSPECTED)
            and r.status != Room.RoomStatus.MAINTENANCE for r in resv.desk_rooms
        )
    return {
        "active": "dashboard",
        "arrivals": arrivals,
        "in_house": in_house[:20],
        "in_house_count": in_house.count(),
        "departures_count": _departures(reservations, today).count(),
        "overdue_count": in_house.filter(check_out__lt=now).count(),
        "now": now,
        "board": room_board(rooms),
        "upcoming": (reservations.filter(check_in__date__gt=today, check_in__date__lte=today + timedelta(days=3),
                                         status__in=(S.PENDING, S.CONFIRMED))
                     .select_related("guest").order_by("check_in")[:10]),
        "awaiting_payment": (reservations.filter(status=S.PENDING, check_in__date__gte=today)
                             .select_related("guest", "invoice").order_by("check_in")[:8]),
        "guest_requests": _guest_requests(user),
    }


# ── Accountant ──────────────────────────────────────────────────

def accountant_context(request):
    user = request.user
    today, month_start = _today_bounds()
    invoices = scoped(Invoice.objects.select_related("reservation__guest"), user)
    payments = scoped(Payment.objects.select_related("invoice__reservation__guest"), user)
    open_invoices = list(invoices.filter(status__in=OPEN_INVOICE).order_by("issue_date")[:25])
    method_totals = (payments.filter(status=Payment.PaymentStatus.SUCCESS, payment_date__date__gte=month_start)
                     .values("method").annotate(total=Sum("amount"), n=Count("pk")).order_by("-total"))
    labels = dict(Payment.PaymentMethod.choices)
    from apps.billing import reports
    from .finance_views import refunds_owed

    hotel_ids = None if is_global_user(user) else ([user.hotel_id] if user.hotel_id else [])
    statement = reports.income_statement(month_start, reports.month_end(today), hotel_ids)
    return {
        "active": "finance",
        "statement": statement,
        "series": reports.monthly_series(6, hotel_ids),
        "method_mix": reports.payment_methods(month_start, today, hotel_ids),
        "expense_mix": reports.expense_breakdown(month_start, today, hotel_ids),
        "refunds_owed": refunds_owed(hotel_ids, limit=10),
        "collected_today": collected(payments, today),
        "collected_month": collected(payments, month_start),
        "outstanding_total": outstanding(invoices),
        "open_invoice_count": invoices.filter(status__in=OPEN_INVOICE).count(),
        "open_invoices": open_invoices,
        "recent_payments": payments.order_by("-payment_date")[:10],
        "method_totals": [{"label": labels.get(m["method"], m["method"]), "total": m["total"], "count": m["n"]} for m in method_totals],
        "payment_methods": [c for c in Payment.PaymentMethod.choices if c[0] != Payment.PaymentMethod.PAYSTACK],
        "refund_methods": [(Payment.PaymentMethod.PAYSTACK, "Paystack: straight back to their card or MoMo")]
                          + [c for c in Payment.PaymentMethod.choices if c[0] != Payment.PaymentMethod.PAYSTACK],
    }


# ── Housekeeping ────────────────────────────────────────────────

def housekeeping_context(request):
    user = request.user
    today, _ = _today_bounds()
    rooms = scoped(Room.objects.select_related("room_type"), user)
    reservations = scoped(Reservation.objects.all(), user)
    arriving_room_ids = set(
        reservations.filter(check_in__date=today, status__in=(S.PENDING, S.CONFIRMED))
        .values_list("room_reservations__room_id", flat=True)
    )
    to_clean = list(rooms.filter(status=Room.RoomStatus.AVAILABLE, housekeeping_status=Room.HousekeepingStatus.DIRTY)
                    .order_by("room_number"))
    for room in to_clean:
        room.guest_arriving = room.pk in arriving_room_ids
    to_clean.sort(key=lambda r: (not r.guest_arriving, r.room_number))
    tasks = scoped(Maintenance.objects.select_related("room", "staff", "assigned_to__department"), user, "room__hotel_id")
    coordinator = roles.can(user, roles.ASSIGN_REPAIRS)
    if not coordinator:
        tasks = tasks.filter(assigned_to=user)  # a worker sees the jobs given to them
    from apps.rooms import repairs

    workers = []
    if coordinator and getattr(user, "hotel_id", None):
        workers = [(w, repairs.worker_label(w)) for w in repairs.workers(user.hotel_id)]
    return {
        "coordinator": coordinator,
        "workers": workers,
        "active": "dashboard",
        "to_clean": to_clean,
        "to_inspect": rooms.filter(status=Room.RoomStatus.AVAILABLE, housekeeping_status=Room.HousekeepingStatus.CLEAN)
                      .order_by("room_number"),
        "ready_count": rooms.filter(status=Room.RoomStatus.AVAILABLE, housekeeping_status=Room.HousekeepingStatus.INSPECTED).count(),
        "turnovers": [link.room for resv in _departures(reservations, today) for link in resv.room_reservations.all()],
        "tasks": tasks.filter(status__in=OPEN_TASK).order_by("report_date")[:20],
        "open_task_count": tasks.filter(status__in=OPEN_TASK).count(),
        "report_rooms": rooms.order_by("room_number"),
    }
