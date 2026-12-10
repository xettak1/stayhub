"""
During a stay: what the guest sees and does, and how staff answer.

Guest (signed in, checked in):   /stay/
    room details, room service menu (charged to the bill), complaints with
    the hotel's replies, telling the hotel they'll leave early, the bill.
Staff (front desk + manager):    /staff/guest-requests/
    complaints, room service orders and early-departure requests for their
    hotel; moving a guest to another room from the reservation page.
"""

from datetime import date

from django.contrib.auth.decorators import login_required
from django.db.models import Case, IntegerField, Value, When
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_http_methods

from apps.billing import ledger
from apps.billing.models import Invoice
from apps.common import roles
from apps.common.mixins import is_global_user
from apps.feedback import complaints as complaint_rules
from apps.feedback.models import Complaint
from apps.guests.models import Guest
from apps.reservations.booking import BookingError, changes, pricing
from apps.reservations.booking.dates import Stay
from apps.reservations.models import EarlyDeparture, Reservation
from apps.rooms.models import Room
from apps.services import orders
from apps.services.models import Service, ServiceRequest

from .views import _duty_required, _payload_json, _staff_home

S = Reservation.ReservationStatus


def _error(exc):
    return JsonResponse({"detail": exc.message}, status=exc.status)


def _bad_request():
    return JsonResponse({"detail": "Something in that request was not right. Please try again."}, status=400)


# ── Guest side ───────────────────────────────────────────────────

def guest_of(request):
    if not request.user.is_authenticated or _staff_home(request.user):
        return None
    return Guest.objects.filter(guest_email__iexact=request.user.email or "").first()


def current_stay(guest):
    """The guest's in-house reservation (the latest, if somehow more than one)."""
    if guest is None:
        return None
    return (Reservation.objects.filter(guest=guest, status=S.CHECKED_IN)
            .select_related("hotel").order_by("-actual_check_in").first())


def _guest_reservation(request, payload=None):
    """The signed-in guest's checked-in reservation named in the payload (or their current one)."""
    guest = guest_of(request)
    if guest is None:
        return None
    reservation_id = (payload or {}).get("reservation_id") or request.GET.get("reservation")
    reservations = Reservation.objects.filter(guest=guest).select_related("hotel", "guest")
    if reservation_id:
        return reservations.filter(pk=reservation_id).first()
    return current_stay(guest)


def stay_summary(reservation):
    """Rooms (with photo and rate), nights left and the bill, for the guest's pages."""
    stay = Stay.of(reservation)
    rooms = [link.room for link in reservation.room_reservations.select_related("room__room_type")]
    invoice = Invoice.objects.filter(reservation=reservation).first()
    if invoice is not None:
        ledger.ensure_lines(invoice)
    today = timezone.localdate()
    return {
        "rooms": rooms,
        "room_rates": [(room, pricing.nightly_rate(room)) for room in rooms],
        "arrival": stay.arrival_date,
        "departure": stay.departure_date,
        "nights": stay.nights,
        "nights_left": max(0, (stay.departure_date - today).days),
        "leaving_today": stay.departure_date <= today,
        "invoice": invoice,
        "paid": ledger.amount_paid(invoice) if invoice else 0,
        "credit": ledger.credit_due(invoice) if invoice else 0,
    }


@login_required(login_url="signin")
@ensure_csrf_cookie
def guest_stay(request):
    if _staff_home(request.user):
        return redirect(_staff_home(request.user))
    reservation = _guest_reservation(request)
    if reservation is None or reservation.status != S.CHECKED_IN:
        return render(request, "frontend/guest_stay.html", {"reservation": None, "past": reservation})
    pending_departure = reservation.early_departures.filter(status=EarlyDeparture.Status.REQUESTED).first()
    context = {
        "reservation": reservation,
        "hotel": reservation.hotel,
        "menu": orders.menu(reservation.hotel_id),
        "my_orders": reservation.service_requests.select_related("service").order_by("-request_time")[:20],
        "complaints": reservation.complaints.select_related("room").order_by("-created_at"),
        "categories": Complaint.Category.choices,
        "pending_departure": pending_departure,
        "departures": reservation.early_departures.exclude(status=EarlyDeparture.Status.REQUESTED)[:5],
        "retake": changes.open_retake(reservation),
        "fee_nights": changes.fee_nights(),
        "today": timezone.localdate(),
        # Tab badges: things still under way
        "active_orders": reservation.service_requests.filter(status__in=(
            ServiceRequest.RequestStatus.PENDING, ServiceRequest.RequestStatus.IN_PROGRESS)).count(),
        "open_complaints": reservation.complaints.exclude(status=Complaint.Status.RESOLVED).count(),
        **stay_summary(reservation),
    }
    return render(request, "frontend/guest_stay.html", context)


@require_http_methods(["POST"])
def api_stay_order(request):
    payload = _payload_json(request)
    if payload is None:
        return _bad_request()
    reservation = _guest_reservation(request, payload)
    if reservation is None:
        return JsonResponse({"detail": "Please sign in with the account you booked with."}, status=403)
    service = Service.objects.filter(pk=payload.get("service_id"), hotel_id=reservation.hotel_id).first()
    if service is None:
        return JsonResponse({"detail": "That item is no longer on the menu."}, status=404)
    try:
        order = orders.place_order(reservation, service, payload.get("quantity", 1), payload.get("note", ""))
    except BookingError as exc:
        return _error(exc)
    cost = order.charge.amount + ledger.tax_on(order.charge.amount)
    billed = f"GH₵{cost:,.2f} (incl. VAT) was added to your bill." if cost else "It's free of charge."
    return JsonResponse({"detail": f"Ordered {service.service_name} × {order.quantity}. {billed}"})


@require_http_methods(["POST"])
def api_stay_order_cancel(request):
    payload = _payload_json(request)
    if payload is None:
        return _bad_request()
    guest = guest_of(request)
    order = ServiceRequest.objects.select_related("service", "resv").filter(pk=payload.get("order_id"), resv__guest=guest).first() if guest else None
    if order is None:
        return JsonResponse({"detail": "Order not found."}, status=404)
    try:
        orders.cancel_by_guest(order)
    except BookingError as exc:
        return _error(exc)
    return JsonResponse({"detail": "Order cancelled and taken off your bill."})


@require_http_methods(["POST"])
def api_stay_complaint(request):
    payload = _payload_json(request)
    if payload is None:
        return _bad_request()
    reservation = _guest_reservation(request, payload)
    if reservation is None:
        return JsonResponse({"detail": "Please sign in with the account you booked with."}, status=403)
    try:
        complaint_rules.file_complaint(reservation, payload.get("category"), payload.get("description"), payload.get("urgent"))
    except BookingError as exc:
        return _error(exc)
    return JsonResponse({"detail": "Thank you. The front desk has your message and will reply here shortly."})


def _parse_day(raw):
    try:
        return date.fromisoformat(str(raw or "").strip())
    except ValueError:
        raise BookingError("Choose the day you want to leave.", 400)


@require_http_methods(["GET"])
def api_stay_departure_quote(request):
    reservation = _guest_reservation(request)
    if reservation is None:
        return JsonResponse({"detail": "Please sign in with the account you booked with."}, status=403)
    if request.GET.get("retake"):
        request_obj = changes.open_retake(reservation)
        try:
            if request_obj is None:
                raise BookingError("There is nothing to take back.", 404)
            quote = changes.quote_retake(request_obj, _parse_day(request.GET.get("date")))
        except BookingError as exc:
            return _error(exc)
        return JsonResponse({"nights": quote.nights, "charge": f"{quote.charge:,.2f}", "new_total": f"{quote.new_total:,.2f}",
                             "paid": f"{quote.paid:,.2f}", "to_pay": f"{quote.to_pay:,.2f}"})
    try:
        quote = changes.quote_early_departure(reservation, _parse_day(request.GET.get("date")))
    except BookingError as exc:
        return _error(exc)
    return JsonResponse({
        "unused_nights": quote.unused_nights,
        "nights_credit": f"{quote.nights_credit:,.2f}",
        "fee": f"{quote.fee:,.2f}",
        "new_total": f"{quote.new_total:,.2f}",
        "paid": f"{quote.paid:,.2f}",
        "refund": f"{quote.refund:,.2f}",
        "to_pay": f"{quote.to_pay:,.2f}",
    })


@require_http_methods(["POST"])
def api_stay_departure(request):
    payload = _payload_json(request)
    if payload is None:
        return _bad_request()
    reservation = _guest_reservation(request, payload)
    if reservation is None:
        return JsonResponse({"detail": "Please sign in with the account you booked with."}, status=403)
    try:
        if payload.get("withdraw"):
            pending = reservation.early_departures.filter(status=EarlyDeparture.Status.REQUESTED).first()
            if pending is None:
                return JsonResponse({"detail": "There is no request to withdraw."}, status=404)
            changes.withdraw_early_departure(pending)
            return JsonResponse({"detail": "Request withdrawn. Your stay is unchanged."})
        if payload.get("retake"):
            request_obj = changes.open_retake(reservation)
            if request_obj is None:
                return JsonResponse({"detail": "The time to change your mind has passed. Please ask the front desk."}, status=409)
            _, quote = changes.retake(request_obj, _parse_day(payload.get("date")), payload.get("reason", ""))
            owed = f" GH₵{quote.to_pay:,.2f} is left to pay." if quote.to_pay else ""
            return JsonResponse({"detail": f"Great, you're staying until {quote.departure:%a %d %b}.{owed}"})
        request_obj = changes.request_early_departure(reservation, _parse_day(payload.get("date")), payload.get("reason", ""))
    except BookingError as exc:
        return _error(exc)
    from apps.notifications.alerts import notify_hotel

    rooms = ", ".join(r.room_number for r in Room.objects.filter(room_reservations__resv=reservation))
    notify_hotel(reservation.hotel_id, f"Early departure: {reservation.guest.guest_name} (room {rooms}) wants to "
                                       f"leave on {request_obj.new_departure:%a %d %b} instead of "
                                       f"{Stay.of(reservation).departure_date:%a %d %b}.")
    return JsonResponse({"detail": "Request sent. The front desk will confirm it and adjust your bill."})


# ── Staff side ───────────────────────────────────────────────────

def _scoped(queryset, user, field="hotel_id"):
    if is_global_user(user):
        return queryset
    if not getattr(user, "hotel_id", None):
        return queryset.none()
    return queryset.filter(**{field: user.hotel_id})


def guest_request_counts(user):
    """Open complaints, active orders, pending departures: for badges on dashboards."""
    return {
        "complaints": _scoped(Complaint.objects.exclude(status=Complaint.Status.RESOLVED), user).count(),
        "orders": _scoped(ServiceRequest.objects.filter(status__in=(ServiceRequest.RequestStatus.PENDING,
                                                                     ServiceRequest.RequestStatus.IN_PROGRESS)),
                          user, "resv__hotel_id").count(),
        "departures": _scoped(EarlyDeparture.objects.filter(status=EarlyDeparture.Status.REQUESTED),
                              user, "resv__hotel_id").count(),
    }


@ensure_csrf_cookie
@_duty_required(roles.GUEST_CARE)
def staff_guest_requests(request):
    user = request.user
    open_first = Case(When(status=Complaint.Status.OPEN, then=Value(0)),
                      When(status=Complaint.Status.IN_PROGRESS, then=Value(1)), default=Value(2),
                      output_field=IntegerField())
    complaints = (_scoped(Complaint.objects.select_related("guest", "room", "handled_by", "resv"), user)
                  .annotate(rank=open_first).order_by("rank", "-urgent", "-created_at"))
    active = (ServiceRequest.RequestStatus.PENDING, ServiceRequest.RequestStatus.IN_PROGRESS)
    service_orders = _scoped(ServiceRequest.objects.select_related("service", "resv__guest", "charge"), user, "resv__hotel_id")
    departures = _scoped(EarlyDeparture.objects.select_related("resv__guest", "handled_by"), user, "resv__hotel_id")
    pending = list(departures.filter(status=EarlyDeparture.Status.REQUESTED).order_by("new_departure"))
    for req in pending:
        req.rooms = ", ".join(r.room_number for r in Room.objects.filter(room_reservations__resv=req.resv))
        try:
            req.quote = changes.quote_early_departure(req.resv, req.new_departure)
        except BookingError as exc:
            req.quote, req.problem = None, exc.message
    orders_active = list(service_orders.filter(status__in=active).order_by("request_time"))
    for order in orders_active:
        order.rooms = ", ".join(r.room_number for r in Room.objects.filter(room_reservations__resv=order.resv))
    return render(request, "frontend/staff_guest_requests.html", {
        "active": "guest_requests",
        "tab": request.GET.get("tab", "complaints"),
        "open_complaints": [c for c in complaints if c.status != Complaint.Status.RESOLVED],
        "resolved_complaints": [c for c in complaints if c.status == Complaint.Status.RESOLVED][:15],
        "orders_active": orders_active,
        "orders_done": service_orders.exclude(status__in=active).order_by("-request_time")[:15],
        "departures_pending": pending,
        "departures_done": departures.exclude(status=EarlyDeparture.Status.REQUESTED).order_by("-decided_at")[:15],
        "fee_nights": changes.fee_nights(),
        "now": timezone.now(),
        "counts": guest_request_counts(user),
    })


def _staff_object(request, model, field="hotel_id"):
    """(object, payload, None) for a staff POST about an object at the user's hotel, else (None, None, error)."""
    if not roles.can(request.user, roles.GUEST_CARE):
        return None, None, JsonResponse({"detail": "You do not have permission to handle guest requests."}, status=403)
    payload = _payload_json(request)
    if payload is None:
        return None, None, _bad_request()
    obj = model.objects.filter(pk=payload.get("id")).first()
    if obj is None:
        return None, None, JsonResponse({"detail": "Not found."}, status=404)
    hotel_id = obj
    for part in field.split("__"):
        hotel_id = getattr(hotel_id, part)
    if not is_global_user(request.user) and hotel_id != request.user.hotel_id:
        return None, None, JsonResponse({"detail": "You can only handle requests at your hotel."}, status=403)
    return obj, payload, None


@require_http_methods(["POST"])
def staff_complaint_respond(request):
    complaint, payload, error = _staff_object(request, Complaint)
    if error:
        return error
    try:
        complaint_rules.respond(complaint, payload.get("status"), payload.get("response", ""), request.user,
                                send_to_maintenance=bool(payload.get("send_to_maintenance")))
    except BookingError as exc:
        return _error(exc)
    note = " A repair task was opened and housekeeping was alerted." if payload.get("send_to_maintenance") else ""
    return JsonResponse({"detail": f"Complaint #{complaint.pk} is now {complaint.get_status_display().lower()}.{note}"})


@require_http_methods(["POST"])
def staff_order_status(request):
    order, payload, error = _staff_object(request, ServiceRequest, "resv__hotel_id")
    if error:
        return error
    try:
        orders.set_status(order, payload.get("status"), request.user)
    except BookingError as exc:
        return _error(exc)
    return JsonResponse({"detail": f"Order #{order.pk} is now {order.get_status_display().lower()}."})


@require_http_methods(["POST"])
def staff_departure_decide(request):
    request_obj, payload, error = _staff_object(request, EarlyDeparture, "resv__hotel_id")
    if error:
        return error
    try:
        if payload.get("decision") == "waive_retake_fee":
            changes.waive_retake_fee(request_obj, payload.get("note", ""), request.user)
            return JsonResponse({"detail": "Fee waived; the guest has been told."})
        if payload.get("decision") == "approve":
            _, quote = changes.approve_early_departure(request_obj, bool(payload.get("waive_fee")), payload.get("note", ""), request.user)
            refund = ""
            if quote.refund:
                sent = quote.sent_to_paystack
                refund = (" The refund went back through Paystack." if sent >= quote.refund else
                          f" GH₵{sent:,.2f} went back through Paystack; accounts must refund GH₵{quote.refund - sent:,.2f}." if sent else
                          f" Refund due to the guest: GH₵{quote.refund:,.2f}.")
            owed = f" The guest still owes GH₵{quote.to_pay:,.2f}." if quote.to_pay else ""
            return JsonResponse({"detail": f"Approved. Check-out is now {quote.new_departure:%a %d %b}.{refund}{owed}"})
        changes.decline_early_departure(request_obj, payload.get("note", ""), request.user)
    except BookingError as exc:
        return _error(exc)
    return JsonResponse({"detail": "Request declined; the guest will see your note."})


@require_http_methods(["POST"])
def staff_move_room(request):
    if not roles.can(request.user, roles.MOVE_ROOMS):
        return JsonResponse({"detail": "You do not have permission to move guests between rooms."}, status=403)
    payload = _payload_json(request)
    if payload is None:
        return _bad_request()
    reservation = Reservation.objects.select_related("guest", "hotel").filter(pk=payload.get("reservation_id")).first()
    if reservation is None:
        return JsonResponse({"detail": "Reservation not found."}, status=404)
    if not is_global_user(request.user) and reservation.hotel_id != request.user.hotel_id:
        return JsonResponse({"detail": "You can only move guests at your hotel."}, status=403)
    from_room = Room.objects.filter(pk=payload.get("from_room_id")).first()
    to_room = Room.objects.filter(pk=payload.get("to_room_id")).first()
    if from_room is None or to_room is None:
        return JsonResponse({"detail": "Choose the room to move from and the room to move to."}, status=400)
    try:
        move = changes.move_room(reservation, from_room, to_room, payload.get("reason"), payload.get("note", ""), request.user)
    except BookingError as exc:
        return _error(exc)
    money = ""
    if move.rate_difference and move.nights_affected:
        total = move.rate_difference * move.nights_affected
        total += ledger.tax_on(total)
        money = (f" GH₵{total:,.2f} (incl. VAT) was added to the bill." if total > 0
                 else f" GH₵{-total:,.2f} (incl. VAT) was credited to the guest.")
    return JsonResponse({"detail": f"{reservation.guest.guest_name} moved from room {from_room.room_number} "
                                   f"to room {to_room.room_number}.{money}"})


def move_options(reservation):
    """For the reservation page: free rooms with how each would change the bill."""
    current = [link.room for link in reservation.room_reservations.select_related("room__room_type")]
    if not current or reservation.status not in changes.MOVABLE:
        return current, [], 0
    nights, _ = changes.nights_left(reservation)
    base_rate = pricing.nightly_rate(current[0])
    options = []
    for room in changes.rooms_to_move_to(reservation)[:60]:
        rate = pricing.nightly_rate(room)
        options.append({"room": room, "rate": rate, "difference": rate - base_rate})
    return current, options, nights
